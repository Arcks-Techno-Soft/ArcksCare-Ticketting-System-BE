"""Installation signing flow — mirrors services/signing.py."""
from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models.installation import (
    Installation,
    InstallationResolution,
    InstallationResolutionMedia,
    InstallationStatus,
)
from ..models.user import ADMIN_MANAGER_ROLES, User
from .installation_pdf import generate_installation_pdf
from .pdf_generator import CR001_SIGNOFF
from .installation_workflow import _log_event
from .signing import (
    FieldCollection,
    _store_customer_photo,
    all_or_nothing,
    check_customer_images,
    claim_customer_signature,
)
from .storage import get_storage

logger = logging.getLogger("skposcare.installation_signing")


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def _customer_sign_url(token: str) -> str:
    base = get_settings().customer_sign_url_base.rstrip("/")
    return f"{base}/sign-install/{token}"


def _require_resolution(installation: Installation) -> InstallationResolution:
    if installation.resolution is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This installation has no resolution yet — close it first.",
        )
    return installation.resolution


def create_resolution_with_token(
    db: Session, installation: Installation
) -> Tuple[InstallationResolution, str]:
    if installation.resolution is not None:
        return installation.resolution, _customer_sign_url(
            installation.resolution.customer_sign_token
        )

    settings = get_settings()
    token = _new_token()
    expires = datetime.now(timezone.utc) + timedelta(days=settings.customer_sign_token_ttl_days)
    resolution = InstallationResolution(
        installation_id=installation.id,
        customer_sign_token=token,
        customer_sign_token_expires_at=expires,
    )
    db.add(resolution)
    db.flush()
    return resolution, _customer_sign_url(token)


def _assert_customer_can_sign(
    installation: Installation, resolution: InstallationResolution, *, on_site: bool
) -> None:
    """Only a COMPLETED installation is signed, and not on site while a field
    link is active."""
    if on_site and resolution.field_sign_link_generated_at is not None:
        detail = (
            "A remote signing link is active for this installation — "
            "on-site signing is disabled."
        )
    elif installation.status == InstallationStatus.CLOSED.value:
        detail = "This installation is already closed, so it can't be signed."
    elif installation.status != InstallationStatus.COMPLETED.value:
        detail = "The installation must be completed before the customer can sign."
    else:
        return
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def save_installation_pdf(
    storage, installation: Installation, resolution: InstallationResolution, saved_files: list
) -> None:
    """Generate and save the installation's PDF. Used inside all_or_nothing()."""
    meta = storage.save_bytes(
        generate_installation_pdf(installation, resolution),
        "application/pdf", installation.reference, f"installation-{installation.reference}.pdf",
    )
    saved_files.append(meta["storage_url"])
    resolution.pdf_storage_key = meta["storage_url"]
    resolution.pdf_generated_at = datetime.now(timezone.utc)


def close_signed_installation(
    db: Session, installation: Installation, actor: Optional[User], note: Optional[str] = None
) -> None:
    """Set CLOSED and log it. The caller commits, and alerts the sales rep."""
    prev = installation.status
    installation.status = InstallationStatus.CLOSED.value
    installation.closed_at = datetime.now(timezone.utc)
    _log_event(
        db, installation=installation, actor=actor, event_type="CLOSED",
        from_status=prev, to_status=installation.status, note=note,
    )


def record_customer_signature_via_engineer(
    db: Session,
    installation: Installation,
    actor: User,
    *,
    signer_name: str,
    image_bytes: bytes,
    content_type: str = "image/png",
    photo_bytes: bytes | None = None,
    photo_content_type: str | None = None,
) -> InstallationResolution:
    """The assignee captures the customer's signature on site."""
    if installation.assigned_engineer_id != actor.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the assignee can capture the customer's signature",
        )
    return record_customer_signature(
        db, installation, _require_resolution(installation),
        signer_name=signer_name,
        image_bytes=image_bytes,
        content_type=content_type,
        actor=actor,
        photo_bytes=photo_bytes,
        photo_content_type=photo_content_type,
    )


def record_customer_signature(
    db: Session,
    installation: Installation,
    resolution: InstallationResolution,
    *,
    signer_name: str,
    image_bytes: bytes,
    content_type: str = "image/png",
    actor: Optional[User] = None,
    photo_bytes: bytes | None = None,
    photo_content_type: str | None = None,
    field: Optional[FieldCollection] = None,
) -> InstallationResolution:
    """Record the customer's signature and complete sign-off (FR-SIG-05): save
    the signature and optional photo, generate the PDF and close the
    installation, then alert the sales rep once.

    `actor` is the assignee capturing it on site, or None for the field link,
    where `field` is what the sub-engineer adds (FR-SIG-08).
    All or nothing (NFR-07), and only one of two simultaneous requests succeeds
    (NFR-08), as for tickets.
    """
    if not signer_name.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Customer name is required.",
        )
    check_customer_images(image_bytes, photo_bytes, photo_content_type)
    if field is not None:
        field.check_files()

    storage = get_storage()
    reference = installation.reference
    with all_or_nothing(
        db, storage, reference, "The signature couldn't be saved"
    ) as saved_files:
        claim_customer_signature(db, resolution)
        _assert_customer_can_sign(installation, resolution, on_site=actor is not None)

        meta = storage.save_bytes(
            image_bytes, content_type, reference, f"signature-customer-{reference}.png"
        )
        saved_files.append(meta["storage_url"])
        resolution.customer_signer_name = signer_name.strip()[:120]
        resolution.customer_signature_storage_key = meta["storage_url"]
        _log_event(
            db, installation=installation, actor=actor, event_type="CUSTOMER_SIGNED",
            payload={
                "signer_name": resolution.customer_signer_name, **CR001_SIGNOFF,
                **(field.collector(installation, resolution) if field is not None else {}),
            },
        )
        if photo_bytes:
            _store_customer_photo(
                storage, reference, resolution, photo_bytes, photo_content_type,
                datetime.now(timezone.utc),
            )
            saved_files.append(resolution.customer_photo_storage_key)
            _log_event(
                db, installation=installation, actor=actor,
                event_type="CUSTOMER_PHOTO_CAPTURED",
            )
        if field is not None:
            count = field.save_media(
                storage, reference, resolution, InstallationResolutionMedia, saved_files
            )
            if count:
                _log_event(
                    db, installation=installation, actor=None,
                    event_type="RESOLUTION_MEDIA_UPLOADED", payload={"count": count},
                )
        db.flush()
        db.expire(installation, ["events"])  # the PDF reads the event just logged

        save_installation_pdf(storage, installation, resolution, saved_files)
        close_signed_installation(db, installation, actor)
        db.commit()

    db.refresh(installation)
    db.refresh(resolution)
    # Local import avoids any import cycle through the notify service.
    from .installation_notify import notify_sales_rep_closed
    notify_sales_rep_closed(installation.id)
    logger.info(
        "Customer signed installation %s (%s) - closed",
        reference, resolution.customer_signer_name,
    )
    return resolution


# --------------------------- off-field signing --------------------------- #
#
# An Admin/Manager/assignee generates a tokenized public link and sends it to
# the sub-engineer manually (WhatsApp etc.). The sub-engineer opens it on site
# and collects the customer's signature and optional photos of the completed
# installation. Mirrors services/signing.py for tickets.


def _field_sign_url(token: str) -> str:
    base = get_settings().customer_sign_url_base.rstrip("/")
    return f"{base}/field-sign-install/{token}"


def generate_field_sign_link(
    db: Session, installation: Installation, actor: User
) -> Tuple[InstallationResolution, str]:
    """Mint (or re-return) the off-field signing link for an installation.

    Reuses the resolution's existing `customer_sign_token` rather than minting
    a new one, and stamps `field_sign_link_generated_at` to switch the
    installation into off-field mode (on-site app signing is then locked).
    Idempotent — calling it again returns the same URL.
    """
    if actor.role not in ADMIN_MANAGER_ROLES and installation.assigned_engineer_id != actor.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the assignee, a Manager, or an Admin can generate this link.",
        )
    resolution = _require_resolution(installation)
    if resolution.customer_signed_at is not None or resolution.engineer_signed_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This installation is already signed off.",
        )
    if not installation.sub_engineers:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Add at least one sub-engineer before generating the signing link.",
        )
    if resolution.field_sign_link_generated_at is None:
        resolution.field_sign_link_generated_at = datetime.now(timezone.utc)
        _log_event(
            db, installation=installation, actor=actor,
            event_type="FIELD_SIGN_LINK_GENERATED",
        )
        db.commit()
        db.refresh(resolution)
    return resolution, _field_sign_url(resolution.customer_sign_token)


def ensure_installation_field_signing_columns(engine) -> None:
    """Add the off-field signing columns to `installation_resolutions`.

    `create_all` doesn't add columns to existing tables, so apply small
    idempotent ALTERs. Works on SQLite + Postgres; scoped to DB_SCHEMA.
    """
    from sqlalchemy import inspect, text

    from ..database import MIGRATION_SCHEMA, qualify

    insp = inspect(engine)
    if "installation_resolutions" not in insp.get_table_names(schema=MIGRATION_SCHEMA):
        return  # Fresh DB — create_all will include the columns.
    columns = {
        c["name"]
        for c in insp.get_columns("installation_resolutions", schema=MIGRATION_SCHEMA)
    }
    ts_type = "TIMESTAMPTZ" if engine.dialect.name == "postgresql" else "TIMESTAMP"
    tbl = qualify("installation_resolutions")
    stmts: list[str] = []
    if "engineer_signer_name" not in columns:
        stmts.append(f"ALTER TABLE {tbl} ADD COLUMN engineer_signer_name VARCHAR(120)")
    if "field_sign_link_generated_at" not in columns:
        stmts.append(f"ALTER TABLE {tbl} ADD COLUMN field_sign_link_generated_at {ts_type}")
    if "signed_by_sub_engineer_id" not in columns:
        stmts.append(f"ALTER TABLE {tbl} ADD COLUMN signed_by_sub_engineer_id INTEGER")
    if not stmts:
        return
    with engine.begin() as conn:
        for stmt in stmts:
            conn.execute(text(stmt))
    logger.info(
        "Added off-field signing columns to installation_resolutions (%d)", len(stmts)
    )


def get_installation_resolution_by_token(
    db: Session, token: str
) -> Tuple[Installation, InstallationResolution]:
    """Resolve a public signing token to its installation + resolution."""
    res = (
        db.query(InstallationResolution)
        .filter(InstallationResolution.customer_sign_token == token)
        .one_or_none()
    )
    if res is None:
        raise HTTPException(status_code=404, detail="Signing link not found")
    if (
        res.customer_sign_token_expires_at
        and res.customer_sign_token_expires_at.replace(tzinfo=timezone.utc)
        < datetime.now(timezone.utc)
    ):
        raise HTTPException(status_code=410, detail="Signing link expired")
    inst = (
        db.query(Installation)
        .filter(Installation.id == res.installation_id)
        .one()
    )
    return inst, res
