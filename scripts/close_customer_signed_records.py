"""CR-001 changeover: finish records stuck waiting for the engineer's signature
(FR-SIG-18).

Before CR-001 a record needed the engineer's signature after the customer's.
That step is gone, so a record the customer signed on the old build would wait
forever. This script finds them, generates their PDFs and applies the normal
closing rules (FR-SIG-06):

  * RESOLVED site-visit tickets, not cancelled: closed, or left RESOLVED while
    payment or a parts shipment still blocks them. Those close by themselves
    later, when the payment is verified or the last shipment is delivered.
  * COMPLETED installations: closed.

Every record gets one event with the note below, which is also how a second run
knows to skip it. No WhatsApp or other message is sent. Each record is saved on
its own: if one fails, it is left unchanged, the others continue, and it is
tried again on the next run.

Run it after the CR-001 backend is deployed, from the backend dir with the app venv:
    python -m scripts.close_customer_signed_records          # dry run
    python -m scripts.close_customer_signed_records --apply  # write
"""
import sys

from fastapi import HTTPException
from sqlalchemy import select

import app.models  # noqa: F401  (register mappers)
from app.models import ticket_engineer, ticket_reminder  # noqa: F401
from app.database import DB_SCHEMA, SessionLocal, engine
from app.models.installation import Installation, InstallationResolution, InstallationStatus
from app.models.resolution import Resolution
from app.models.ticket import ServiceType, Ticket, TicketStatus
from app.services.installation_signing import close_signed_installation, save_installation_pdf
from app.services.pdf_generator import signed_before_cr001
from app.services.signing import all_or_nothing, finish_signoff, save_resolution_pdf
from app.services.storage import get_storage
from app.services.ticket_workflow import _log_event, payment_blocks_close

NOTE = "Closed by CR-001 changeover"

TICKETS = (
    select(Ticket.id).join(Resolution, Resolution.ticket_id == Ticket.id).where(
        Ticket.status == TicketStatus.RESOLVED.value,
        Ticket.service_type == ServiceType.SITE_VISIT.value,
        Ticket.deleted_at.is_(None),
        Resolution.customer_signed_at.isnot(None),
        Resolution.engineer_signed_at.is_(None),
    ).order_by(Ticket.id)
)
INSTALLATIONS = (
    select(Installation.id)
    .join(InstallationResolution, InstallationResolution.installation_id == Installation.id)
    .where(
        Installation.status == InstallationStatus.COMPLETED.value,
        InstallationResolution.customer_signed_at.isnot(None),
        InstallationResolution.engineer_signed_at.is_(None),
    ).order_by(Installation.id)
)


def _is_stuck(record) -> bool:
    """False if already handled here, or signed on the new build: such a ticket
    is only waiting for payment or parts."""
    return signed_before_cr001(record.events) and all(e.note != NOTE for e in record.events)


def _blockers(ticket: Ticket) -> str:
    reasons = []
    if payment_blocks_close(ticket):
        reasons.append("payment not settled")
    if any(s.delivered_at is None for s in ticket.shipments):
        reasons.append("parts in transit")
    return " and ".join(reasons)


def _outcome(record, apply: bool) -> str:
    blockers = _blockers(record) if isinstance(record, Ticket) else ""
    if blockers:
        return f"stays RESOLVED: {blockers}"
    return "CLOSED" if apply else "would be CLOSED"


def _finish(db, storage, record, saved_files) -> None:
    """Make the PDF, unless it already has one, then close the record or note
    what blocks it."""
    resolution = record.resolution
    is_ticket = isinstance(record, Ticket)
    if resolution.pdf_storage_key is None or resolution.pdf_generated_at is None:
        save_pdf = save_resolution_pdf if is_ticket else save_installation_pdf
        save_pdf(storage, record, resolution, saved_files)
    if not is_ticket:
        close_signed_installation(db, record, None, NOTE)
    elif not finish_signoff(db, record, None, NOTE) and not payment_blocks_close(record):
        # Only parts block it. Payment logs its own event, parts do not.
        _log_event(db, ticket=record, actor=None, event_type="PDF_GENERATED", note=NOTE)


def run(session_factory, apply: bool = False) -> tuple[int, int]:
    """List, and with apply=True finish, the stuck records. Returns (found, failed)."""
    found = failed = 0
    storage = get_storage() if apply else None
    for model, query, label in (
        (Ticket, TICKETS, "Ticket"), (Installation, INSTALLATIONS, "Installation"),
    ):
        with session_factory() as db:
            ids = db.scalars(query).all()
        for record_id in ids:
            with session_factory() as db:
                if apply:  # hold the record, then check it again
                    db.execute(select(model.id).where(model.id == record_id).with_for_update())
                    if db.scalar(query.where(model.id == record_id)) is None:
                        continue
                record = db.get(model, record_id)
                if not _is_stuck(record):
                    continue
                found += 1
                reference, outcome = record.reference, _outcome(record, apply)
                if apply:
                    try:
                        with all_or_nothing(
                            db, storage, reference, "The record couldn't be finished"
                        ) as saved_files:
                            _finish(db, storage, record, saved_files)
                            db.commit()
                    except HTTPException as exc:
                        failed += 1
                        outcome = f"FAILED, not changed: {exc.__cause__ or exc.detail}"
                print(f"  {label:<13} {reference:<16} {outcome}")
    print(f"{found} records")
    if failed:
        print(f"{failed} FAILED. They were not changed. Fix the cause and run again.")
    if found and not apply:
        print("[DRY RUN] No changes written. Re-run with --apply.")
    return found, failed


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    args = sys.argv[1:]
    if any(a != "--apply" for a in args):
        print("Unknown option. Only --apply is accepted.")
        return 2
    print(f"Database: {engine.url.host or 'local file'} / {engine.url.database} (schema {DB_SCHEMA})")
    _, failed = run(SessionLocal, apply="--apply" in args)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
