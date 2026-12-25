"""One-off correction: take the hold mark off tickets that are already CLOSED.

Force-closing a held ticket used to leave held_at / held_by_id / hold_reason
set, so the ticket kept showing as "On hold". force_close() now clears them;
this script corrects tickets closed before that fix.

Hold history is kept: the original HELD event is not touched, and the cleared
values are copied into a new HOLD_CLEARED event (which is also how to undo it).
No RESUMED event is written, because the SLA report would then start counting
the ticket's unfinished stage again.

Soft-deleted tickets are included, since they can be restored. Installations
are only reported, never changed. Safe to run again: it finds nothing.

Usage (from the backend dir, with the app venv):
    python -m scripts.clear_hold_on_closed_tickets          # dry run
    python -m scripts.clear_hold_on_closed_tickets --apply  # write
"""
import sys

import app.models  # noqa: F401  (register mappers)
from app.models import ticket_engineer, ticket_reminder  # noqa: F401
from app.database import DB_SCHEMA, SessionLocal, engine
from app.models.installation import Installation, InstallationStatus
from app.models.ticket import Ticket, TicketStatus
from app.services.reports import _closed_at
from app.services.ticket_workflow import _log_event, clear_hold

NOTE = "Hold mark removed: the ticket was already closed (one-time correction)."


def run(session_factory, apply: bool = False) -> int:
    """List, and with apply=True correct, the affected tickets. Returns how
    many tickets were found."""
    with session_factory() as db:
        stuck = (
            db.query(Installation)
            .filter(
                Installation.status == InstallationStatus.CLOSED.value,
                Installation.held_at.isnot(None),
            )
            .order_by(Installation.id)
            .all()
        )
        print(f"Closed installations with a hold mark: {len(stuck)} (expected 0, never changed here)")
        for i in stuck:
            print(f"  {i.reference}")

        tickets = (
            db.query(Ticket)
            .filter(Ticket.status == TicketStatus.CLOSED.value, Ticket.held_at.isnot(None))
            .order_by(Ticket.id)
            .all()
        )
        print(f"Closed tickets with a hold mark: {len(tickets)}")
        for t in tickets:
            held_by = t.held_by.name if t.held_by else "unknown"
            deleted = "  [deleted]" if t.deleted_at is not None else ""
            print(f"  {t.reference}{deleted}")
            print(f"      held since {t.held_at} by {held_by}")
            print(f"      closed     {_closed_at(t) or 'unknown'}")
            print(f"      reason     {t.hold_reason}")
        if not tickets:
            print("Nothing to correct.")
            return 0
        if not apply:
            print("\n[DRY RUN] No changes written. Re-run with --apply.")
            return len(tickets)

        for t in tickets:
            _log_event(
                db, ticket=t, actor=None, event_type="HOLD_CLEARED",
                payload={"previous_hold": clear_hold(t)}, note=NOTE,
            )
        db.commit()  # one transaction: all tickets or none
        print(f"\n[APPLIED] Hold mark removed from {len(tickets)} closed ticket(s).")
        return len(tickets)


def main() -> int:
    # Hold reasons are free text; don't let one crash a Windows console.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    args = sys.argv[1:]
    if any(a != "--apply" for a in args):
        print("Unknown option. Only --apply is accepted.")
        return 2
    print(f"Database: {engine.url.host or 'local file'} / {engine.url.database} (schema {DB_SCHEMA})")
    run(SessionLocal, apply="--apply" in args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
