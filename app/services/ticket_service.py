"""Business logic for ticket creation, deduplication, and lookup."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import MIGRATION_SCHEMA, qualify
from ..models.ticket import PaymentStatus, Ticket, TicketStatus
from ..models.user import User
from ..schemas.ticket import TicketCreate
from ..utils.ticket_id import make_reference

logger = logging.getLogger("skposcare.tickets")


def ensure_raised_by_column(engine: Engine) -> None:
    """Add tickets.raised_by_id if it's missing.

    `create_all` adds new tables but never new columns on existing tables, so
    this small idempotent ALTER backfills the column for databases that
    pre-date the "who raised this ticket" feature. Works on SQLite + Postgres.
    Existing rows get NULL (i.e. customer self-submitted).

    Scoped to DB_SCHEMA so a test backend can NEVER alter the public/production
    table.
    """
    insp = inspect(engine)
    if "tickets" not in insp.get_table_names(schema=MIGRATION_SCHEMA):
        return  # Fresh DB — create_all will include the column.
    existing = {c["name"] for c in insp.get_columns("tickets", schema=MIGRATION_SCHEMA)}
    if "raised_by_id" in existing:
        return
    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {qualify('tickets')} ADD COLUMN raised_by_id INTEGER"))


def ensure_ticket_sales_rep_column(engine: Engine) -> None:
    """Add tickets.sales_rep_id if it's missing.

    Credits a SALES user (or a Manager flagged `is_sales_rep`) with a service
    call. `create_all` adds new tables but never new columns on existing tables,
    so this small idempotent ALTER backfills it for databases that pre-date the
    feature. Nullable so existing rows stay valid. Works on SQLite + Postgres.
    Scoped to DB_SCHEMA so a test backend can NEVER alter the public/production
    table.
    """
    insp = inspect(engine)
    if "tickets" not in insp.get_table_names(schema=MIGRATION_SCHEMA):
        return  # Fresh DB — create_all will include the column.
    existing = {c["name"] for c in insp.get_columns("tickets", schema=MIGRATION_SCHEMA)}
    if "sales_rep_id" in existing:
        return
    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {qualify('tickets')} ADD COLUMN sales_rep_id INTEGER"))


def ensure_contact_person_profile_column(engine: Engine) -> None:
    """Add tickets.contact_person_profile if it's missing.

    `create_all` adds new tables but never new columns on existing tables, so
    this small idempotent ALTER backfills the column for databases that pre-date
    the "contact person profile" feature. Works on SQLite + Postgres. Existing
    rows get NULL. Scoped to DB_SCHEMA so a test backend can NEVER alter the
    public/production table.
    """
    insp = inspect(engine)
    if "tickets" not in insp.get_table_names(schema=MIGRATION_SCHEMA):
        return  # Fresh DB — create_all will include the column.
    existing = {c["name"] for c in insp.get_columns("tickets", schema=MIGRATION_SCHEMA)}
    if "contact_person_profile" in existing:
        return
    with engine.begin() as conn:
        conn.execute(
            text(f"ALTER TABLE {qualify('tickets')} ADD COLUMN contact_person_profile VARCHAR(60)")
        )


def ensure_ticket_soft_delete_columns(engine: Engine) -> None:
    """Add tickets.deleted_at / deleted_by_id if missing.

    Idempotent ALTER so existing prod/SQLite tables gain the soft-delete columns
    without a full migration. Existing rows get NULL (i.e. not deleted). Scoped
    to DB_SCHEMA so a test backend can never alter the public/production table.
    """
    insp = inspect(engine)
    if "tickets" not in insp.get_table_names(schema=MIGRATION_SCHEMA):
        return  # Fresh DB — create_all will include the columns.
    existing = {c["name"] for c in insp.get_columns("tickets", schema=MIGRATION_SCHEMA)}
    with engine.begin() as conn:
        if "deleted_at" not in existing:
            conn.execute(text(f"ALTER TABLE {qualify('tickets')} ADD COLUMN deleted_at TIMESTAMP"))
        if "deleted_by_id" not in existing:
            conn.execute(text(f"ALTER TABLE {qualify('tickets')} ADD COLUMN deleted_by_id INTEGER"))


def ensure_ticket_delete_reason_columns(engine: Engine) -> None:
    """Add tickets.deleted_reason_code / deleted_reason, then backfill them.

    Idempotent, runs on every boot before `create_all`. Both columns are
    nullable with no default, so on PostgreSQL the ADD COLUMN is metadata-only —
    but it still needs a brief ACCESS EXCLUSIVE lock on `tickets` while the old
    instance is serving traffic, so (like ensure_service_type_column) we bound
    the lock wait and retry into a gap rather than stall startup.

    Backfill: tickets deleted before the reason became mandatory get code OTHER
    and the free-text reason from their latest DELETED event (the only place
    it was stored), or "Not recorded" when none was given. Guarded by
    `deleted_reason_code IS NULL`, so it is a no-op once done.
    """
    insp = inspect(engine)
    if "tickets" not in insp.get_table_names(schema=MIGRATION_SCHEMA):
        return  # Fresh DB — create_all will include the columns.
    existing = {c["name"] for c in insp.get_columns("tickets", schema=MIGRATION_SCHEMA)}
    wanted = {"deleted_reason_code": "VARCHAR(30)", "deleted_reason": "TEXT"}
    missing = {name: ddl for name, ddl in wanted.items() if name not in existing}

    is_pg = engine.dialect.name == "postgresql"
    if missing:
        attempts = 6
        for attempt in range(1, attempts + 1):
            try:
                with engine.begin() as conn:
                    if is_pg:
                        conn.execute(text("SET LOCAL lock_timeout = '4s'"))
                        conn.execute(text("SET LOCAL statement_timeout = '120s'"))
                    for name, ddl in missing.items():
                        conn.execute(
                            text(f"ALTER TABLE {qualify('tickets')} ADD COLUMN {name} {ddl}")
                        )
                logger.info("Added tickets delete-reason columns: %s", ", ".join(missing))
                break
            except OperationalError as exc:
                if not is_pg or attempt == attempts:
                    raise
                logger.warning(
                    "tickets busy adding delete-reason columns (attempt %s/%s): %s",
                    attempt, attempts, exc,
                )
                time.sleep(2 * attempt)

    if "ticket_events" not in insp.get_table_names(schema=MIGRATION_SCHEMA):
        return
    tickets = qualify("tickets")
    events = qualify("ticket_events")
    with engine.begin() as conn:
        result = conn.execute(
            text(
                f"UPDATE {tickets} SET deleted_reason_code = 'OTHER', "
                f"deleted_reason = COALESCE(("
                f"  SELECT e.note FROM {events} e"
                f"  WHERE e.ticket_id = {tickets}.id AND e.event_type = 'DELETED'"
                f"    AND e.note IS NOT NULL AND e.note <> ''"
                f"  ORDER BY e.created_at DESC, e.id DESC LIMIT 1"
                f"), 'Not recorded') "
                f"WHERE deleted_at IS NOT NULL AND deleted_reason_code IS NULL"
            )
        )
    if result.rowcount:
        logger.info("Backfilled delete reason on %s previously deleted ticket(s)", result.rowcount)


def ensure_ticket_hold_columns(engine: Engine) -> None:
    """Add tickets.held_at / held_by_id / hold_reason if missing.

    Idempotent ALTER, same pattern as the soft-delete columns. Existing rows
    get NULL — i.e. not on hold — so nothing changes for live tickets.
    """
    insp = inspect(engine)
    if "tickets" not in insp.get_table_names(schema=MIGRATION_SCHEMA):
        return  # Fresh DB — create_all will include the columns.
    existing = {c["name"] for c in insp.get_columns("tickets", schema=MIGRATION_SCHEMA)}
    with engine.begin() as conn:
        if "held_at" not in existing:
            conn.execute(text(f"ALTER TABLE {qualify('tickets')} ADD COLUMN held_at TIMESTAMP"))
        if "held_by_id" not in existing:
            conn.execute(text(f"ALTER TABLE {qualify('tickets')} ADD COLUMN held_by_id INTEGER"))
        if "hold_reason" not in existing:
            conn.execute(text(f"ALTER TABLE {qualify('tickets')} ADD COLUMN hold_reason TEXT"))


# Any not-yet-resolved status. New submissions for the same serial are blocked
# while one of these exists within the dedup window.
OPEN_STATUSES = (
    TicketStatus.OPEN.value,
    TicketStatus.ACKNOWLEDGED.value,
    TicketStatus.ASSIGNED.value,
    TicketStatus.ACCEPTED.value,
    TicketStatus.RESOLVING.value,
)


def find_recent_open_ticket(db: Session, serial_number: str) -> Optional[Ticket]:
    """Return an open ticket for this serial number created within the dedupe window.

    Dedup rule: same `serial_number` cannot raise a 2nd ticket if there's any
    OPEN ticket on it created within the last DUPLICATE_WINDOW_HOURS hours.
    Resolved/closed tickets do NOT block new submissions - if a fix didn't
    stick, the customer should be able to reopen.

    A blank serial (an "Other" product, which has none) never dedups — every
    such ticket would otherwise collide with every other one.
    """
    if not serial_number or not serial_number.strip():
        return None
    settings = get_settings()
    window_start = datetime.now(timezone.utc) - timedelta(hours=settings.duplicate_window_hours)

    stmt = (
        select(Ticket)
        .where(Ticket.serial_number == serial_number.strip().upper())
        .where(Ticket.status.in_(OPEN_STATUSES))
        .where(Ticket.created_at >= window_start)
        .where(Ticket.deleted_at.is_(None))  # a deleted ticket never blocks a new one
        .order_by(Ticket.created_at.desc())
        .limit(1)
    )
    return db.execute(stmt).scalar_one_or_none()


def create_ticket(
    db: Session, payload: TicketCreate, raised_by: Optional[User] = None
) -> Ticket:
    """Persist a new ticket and return it (with the generated reference).

    `raised_by` is the staff user who submitted on a customer's behalf (from
    the mobile/admin app). Leave it None for public customer self-submissions.
    """
    ticket = Ticket(
        raised_by_id=raised_by.id if raised_by is not None else None,
        business_name=payload.business_name.strip(),
        contact_name=payload.contact_name.strip(),
        phone=payload.phone,
        email=(payload.email or "").strip().lower() or None,
        business_type=payload.business_type,
        contact_person_profile=(payload.contact_person_profile or "").strip() or None,
        address_line1=payload.address_line1.strip(),
        address_line2=(payload.address_line2 or "").strip() or None,
        address_line3=(payload.address_line3 or "").strip() or None,
        city=payload.city.strip(),
        state=payload.state.strip(),
        pincode=payload.pincode,
        latitude=payload.latitude,
        longitude=payload.longitude,
        # product_category / issue_category are free strings now (suggested from
        # the enum lists, but "Other" lets the user type a custom value).
        product_category=payload.product_category,
        serial_number=payload.serial_number,
        issue_category=payload.issue_category,
        severity=payload.severity.value,
        description=payload.description.strip(),
        preferred_contact_time=(payload.preferred_contact_time or "").strip() or None,
        status=TicketStatus.OPEN.value,
        # Marks this as a new-flow ticket: once out-of-warranty, it must have
        # payment COLLECTED before it can close. Legacy tickets have NULL here
        # and are never payment-gated.
        payment_status=PaymentStatus.PENDING.value,
        reference="PENDING",  # placeholder, replaced below
    )
    db.add(ticket)
    db.flush()  # assigns ticket.id
    # Prefix the reference with the RTO-style state code (e.g. UP-2026-00042).
    ticket.reference = make_reference(
        ticket.id, state=ticket.state, year=datetime.utcnow().year,
    )
    db.commit()
    db.refresh(ticket)
    return ticket


def hours_remaining_in_window(ticket: Ticket) -> float:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    created = ticket.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    expiry = created + timedelta(hours=settings.duplicate_window_hours)
    return max(0.0, (expiry - now).total_seconds() / 3600.0)
