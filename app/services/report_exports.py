"""Excel report contents: which rows and columns each workbook holds (CR-001).

Column names and order are fixed by SKPC-SRS-001 section 6. Sheet writing,
types and labels live in services/report_workbook.py.

Each report runs a fixed number of queries whatever its size: one per related
table, filtered by the same created-date window in SQL, then one that streams
the main records. Related rows are read as plain columns, not ORM objects, to
keep a 20,000-ticket report small in memory.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session, lazyload
from sqlalchemy.orm.attributes import set_committed_value

from ..models.installation import (
    Installation,
    InstallationAttempt,
    InstallationInvoiceDocument,
    InstallationResolution,
    InstallationStatus,
    InstallationSubEngineer,
)
from ..models.resolution import Resolution
from ..models.shipment import TicketShipment, TicketShipmentItem
from ..models.spare import TicketSpare
from ..models.sub_engineer import SubEngineer
from ..models.ticket import Ticket, TicketAttempt, TicketEvent, TicketStatus, WorkNote
from ..models.ticket_engineer import TicketEngineer
from ..models.user import User
from .report_workbook import (
    Column,
    Kind,
    ReportWindow,
    ReportWorkbook,
    Typed,
    elapsed_seconds,
    yes_no,
)
from .reports import IST, _aware, _closed_at, _ticket_breaches, resolution_seconds
from .spares import compute_charges

_STREAM_BATCH = 500


@dataclass(frozen=True)
class ReportFile:
    """A finished workbook, held in memory."""

    content: BytesIO
    filename: str
    row_count: int  # rows on the main sheet


# --------------------------------------------------------------------------- #
# Shared by both reports
# --------------------------------------------------------------------------- #

LT, DT, DAY, INR, NUM = Kind.LONG_TEXT, Kind.DATETIME, Kind.DATE, Kind.RUPEES, Kind.NUMBER
DEC1, DEC6 = Kind.DECIMAL_1, Kind.DECIMAL_6

_ADDRESS_COLUMNS = [
    Column("Address line 1", width=32),
    Column("Address line 2", width=28),
    Column("Address line 3", width=28),
    Column("City"),
    Column("State"),
    Column("Pincode"),
    Column("Latitude", DEC6, 14),
    Column("Longitude", DEC6, 14),
]
_SIGN_OFF_COLUMNS = [
    Column("Customer signer name", width=24),
    Column("Customer signed at", DT),
    Column("Signature collected by", width=24),
    Column("Customer photo taken"),
    Column("Service document generated at", DT),
]
_ATTEMPT_COLUMNS = [
    Column("Attempt number", NUM),
    Column("Started at", DT),
    Column("Ended at", DT),
    Column("Duration (minutes)", NUM),
    Column("Started by", width=24),
]


def _in_window(stmt: Select, model: Any, window: ReportWindow) -> Select:
    """Limit a query to records created in the window, cancelled tickets out."""
    stmt = stmt.where(model.created_at >= window.start_utc, model.created_at < window.end_utc)
    return stmt.where(Ticket.deleted_at.is_(None)) if model is Ticket else stmt


def _stream(db: Session, model: Any, window: ReportWindow) -> Iterator[Any]:
    """The window's tickets or installations, oldest first, a batch at a time.

    Eager loading is switched off: names and related rows come from the bulk
    queries, so nothing here may trigger a query per record."""
    stmt = (
        _in_window(select(model), model, window)
        .options(lazyload("*"))
        .order_by(model.created_at, model.id)
        .execution_options(yield_per=_STREAM_BATCH)
    )
    return db.execute(stmt).scalars()


def _related(
    db: Session, window: ReportWindow, parent: Any, key: Any, *columns: Any,
    order_by: Sequence[Any], where: Any = None,
) -> Dict[int, List[Any]]:
    """Rows of a related table for every record in the window, in one query,
    grouped by the parent's id."""
    stmt = _in_window(
        select(key.label("parent_id"), *columns).join(parent, parent.id == key), parent, window
    )
    if where is not None:
        stmt = stmt.where(where)
    grouped: Dict[int, List[Any]] = defaultdict(list)
    # Read in batches, so the driver's own copy of the rows stays small.
    for row in db.execute(stmt.order_by(*order_by).execution_options(yield_per=_STREAM_BATCH)):
        grouped[row.parent_id].append(row)
    grouped.default_factory = None
    return grouped


def _counts(db: Session, window: ReportWindow, parent: Any, key: Any, by: Any) -> Dict[int, int]:
    """How many rows of a related table share each value of `by`."""
    stmt = select(by, func.count()).join(parent, parent.id == key).group_by(by)
    return {k: n for k, n in db.execute(_in_window(stmt, parent, window)) if k is not None}


def _resolutions(db: Session, window: ReportWindow, parent: Any, model: Any, key: Any):
    """The sign-off record of each ticket or installation in the window."""
    grouped = _related(
        db, window, parent, key,
        model.customer_signer_name, model.customer_signed_at, model.signed_by_sub_engineer_id,
        model.customer_photo_storage_key, model.pdf_generated_at,
        order_by=[model.id],
    )
    return {parent_id: rows[0] for parent_id, rows in grouped.items()}


def _attempts(db: Session, window: ReportWindow, parent: Any, model: Any, key: Any):
    return _related(
        db, window, parent, key,
        model.id, model.attempt_number, model.started_at, model.ended_at, model.started_by_id,
        order_by=[model.attempt_number, model.id],
    )


def _sub_engineers(db: Session, window: ReportWindow, parent: Any, model: Any, key: Any):
    return _related(
        db, window, parent, key,
        model.id, model.name, model.phone, model.location, model.fee_inr, model.created_at,
        order_by=[model.created_at, model.id],
    )


def _names(db: Session) -> Dict[int, str]:
    """Display name of every staff member, by user id."""
    return dict(db.execute(select(User.id, User.name)).all())


def _address_cells(record: Any) -> List[Any]:
    return [
        record.address_line1, record.address_line2, record.address_line3,
        record.city, record.state, record.pincode, record.latitude, record.longitude,
    ]


def _sign_off_cells(resolution: Any, sub_engineers: Sequence[Any]) -> List[Any]:
    if resolution is None:
        return [None, None, None, yes_no(False), None]
    collected_by = next(
        (s.name for s in sub_engineers if s.id == resolution.signed_by_sub_engineer_id), None
    )
    return [
        resolution.customer_signer_name,
        resolution.customer_signed_at,
        collected_by,
        yes_no(resolution.customer_photo_storage_key),
        resolution.pdf_generated_at,
    ]


def _attempt_cells(attempt: Any, names: Dict[int, str]) -> List[Any]:
    seconds = elapsed_seconds(attempt.started_at, attempt.ended_at)
    return [
        attempt.attempt_number,
        attempt.started_at,
        attempt.ended_at,
        None if seconds is None else round(seconds / 60),
        names.get(attempt.started_by_id),
    ]


def _days(start: Optional[datetime], end: Optional[datetime]) -> Optional[float]:
    seconds = elapsed_seconds(start, end)
    return None if seconds is None else round(seconds / 86_400, 1)


def _fee_total(sub_engineers: Sequence[Any]) -> int:
    return sum(int(s.fee_inr or 0) for s in sub_engineers)


def _joined_names(names: Iterable[Optional[str]]) -> str:
    return ", ".join(n for n in names if n)


def _add_report_info(
    book: ReportWorkbook, name: str, window: ReportWindow, user: User, now: datetime,
    notes: Sequence[str],
) -> None:
    """The last sheet: what the file is, who made it, and what it leaves out."""
    rows: List[Tuple[str, Any]] = [
        ("Report name", name),
        ("Date range", f"{window.date_from:%d-%b-%Y} to {window.date_to:%d-%b-%Y}"),
        ("Date range basis", "Created date, IST"),
        ("Generated at (IST)", Typed(Kind.DATETIME, now)),
        ("Generated by", f"{user.name} ({book.label('role', user.role)})"),
        *((f"Rows in {title}", Typed(Kind.NUMBER, count)) for title, count in book.row_counts),
        *(("Note", note) for note in notes),
    ]
    book.add_sheet("Report info", [Column("Fact", width=36), Column("Value", LT)], rows)


_CURRENCY_NOTE = "Amounts are in Indian rupees as charged, GST included"


# --------------------------------------------------------------------------- #
# Ticket report
# --------------------------------------------------------------------------- #

_TICKET_KEY = [Column("Ticket reference", width=20), Column("Business name", width=32)]

TICKET_COLUMNS: List[Column] = [
    Column("Ticket reference", width=20),
    Column("Created at", DT),
    Column("Status"),
    Column("On hold"),
    Column("Hold reason", LT, 40),
    Column("Held since", DT),
    Column("Service type", width=20),
    Column("Severity"),
    Column("Warranty status"),
    Column("Business name", width=32),
    Column("Business type"),
    Column("Contact name", width=24),
    Column("Contact role"),
    Column("Phone"),
    Column("Email", width=30),
    *_ADDRESS_COLUMNS,
    Column("Product category", width=22),
    Column("Serial number", width=24),
    Column("Issue category", width=24),
    Column("Description", LT),
    Column("Preferred contact time"),
    Column("Raised by", width=24),
    Column("Sales rep", width=24),
    Column("Acknowledged by", width=24),
    Column("Acknowledged at", DT),
    Column("Assigned by", width=24),
    Column("Assigned engineer", width=24),
    Column("Assigned at", DT),
    Column("Additional engineers", width=32),
    Column("Sub-engineers", width=32),
    Column("Accepted at", DT),
    Column("Work started at", DT),
    Column("Attempts", NUM),
    Column("Resolved at", DT),
    Column("Resolution summary", LT),
    Column("Resolution time (hours)", DEC1),
    *_SIGN_OFF_COLUMNS,
    Column("Closed at", DT),
    Column("Close type"),
    Column("Force-close reason", LT, 40),
    Column("Third-party device name", width=24),
    Column("Third-party issue info", LT),
    Column("Third-party ticket ref", width=24),
    Column("Service fee (₹)", INR),
    Column("Spares billed (₹)", INR),
    Column("Amount due (₹)", INR),
    Column("Amount collected (₹)", INR),
    Column("Amount pending (₹)", INR),
    Column("Payment status", width=22),
    Column("Payment collected at", DT),
    Column("Payment collected by", width=24),
    Column("Payment verified at", DT),
    Column("Payment verified by", width=24),
    Column("Sub-engineer fees (₹, internal)", INR),
    Column("Shipments", NUM),
    Column("Shipments not delivered", NUM),
    Column("Escalated"),
    Column("Earliest SLA breach", width=24),
    Column("Last updated at", DT),
]
SPARE_COLUMNS = [
    *_TICKET_KEY,
    Column("Item", width=36),
    Column("From catalogue"),
    Column("Quantity", NUM),
    Column("Unit price (₹)", INR),
    Column("Line total (₹)", INR),
    Column("Billed to customer"),
    Column("Added at", DT),
    Column("Added by", width=24),
]
SHIPMENT_COLUMNS = [
    *_TICKET_KEY,
    Column("Courier", width=24),
    Column("Tracking ID", width=24),
    Column("Items", LT),
    Column("Departed at", DT),
    Column("Delivered at", DT),
    Column("Days in transit", DEC1),
]
TICKET_ATTEMPT_COLUMNS = [*_TICKET_KEY, *_ATTEMPT_COLUMNS, Column("Notes in attempt", NUM)]
ENGINEER_COLUMNS = [
    *_TICKET_KEY,
    Column("Person", width=24),
    Column("Role on ticket", width=22),
    Column("Phone"),
    Column("Location"),
    Column("Fee (₹, internal)", INR),
    Column("Added at", DT),
]

_FORCE_CLOSED = "FORCE_CLOSED"


@dataclass(frozen=True, slots=True)
class _Event:
    """The parts of a ticket event the report and the SLA calculation read.
    `actor` only names who is responsible for a breach, which isn't reported."""

    event_type: str
    from_status: Optional[str]
    to_status: Optional[str]
    note: Optional[str]
    created_at: datetime
    actor: None = None

    @property
    def closes_ticket(self) -> bool:
        """Whether this event is the moment the ticket became closed. A remote
        ticket closes on its RESOLVED event, so the type alone isn't enough."""
        return self.event_type in ("CLOSED", _FORCE_CLOSED) or (
            self.to_status == TicketStatus.CLOSED.value and self.from_status != self.to_status
        )


@dataclass(frozen=True)
class _TicketExtras:
    """Everything related to the window's tickets, by ticket id.

    Each sheet takes (`pop`) the rows only it still needs, so memory is freed
    while the report is being written."""

    names: Dict[int, str]
    spares: Dict[int, List[Any]]
    shipments: Dict[int, List[Any]]
    attempts: Dict[int, List[Any]]
    notes_per_attempt: Dict[int, int]
    sub_engineers: Dict[int, List[Any]]
    engineers: Dict[int, List[Any]]
    events: Dict[int, List[_Event]]
    resolutions: Dict[int, Any]


@dataclass(frozen=True, slots=True)
class _TicketLine:
    """What the other sheets need to know about a ticket already written."""

    id: int
    key: Tuple[str, str]
    spares_billed: bool
    engineer: Optional[str]
    assigned_at: Optional[datetime]


def _load_ticket_extras(db: Session, window: ReportWindow) -> _TicketExtras:
    """One query per related table."""
    shipment_columns = (TicketShipment.id, TicketShipment.courier_name, TicketShipment.tracking_id,
                        TicketShipment.departed_at, TicketShipment.delivered_at)
    events = _related(
        db, window, Ticket, TicketEvent.ticket_id,
        TicketEvent.event_type, TicketEvent.from_status, TicketEvent.to_status,
        TicketEvent.note, TicketEvent.created_at,
        order_by=[TicketEvent.created_at, TicketEvent.id],
        where=or_(
            TicketEvent.event_type.in_(("HELD", "RESUMED", "CLOSED", _FORCE_CLOSED)),
            TicketEvent.to_status == TicketStatus.CLOSED.value,
        ),
    )
    return _TicketExtras(
        names=_names(db),
        spares=_related(
            db, window, Ticket, TicketSpare.ticket_id,
            TicketSpare.id, TicketSpare.catalog_id, TicketSpare.name, TicketSpare.quantity,
            TicketSpare.unit_price_inr, TicketSpare.created_at, TicketSpare.created_by_user_id,
            order_by=[TicketSpare.created_at, TicketSpare.id],
        ),
        shipments=_related(
            db, window, Ticket, TicketShipment.ticket_id, *shipment_columns,
            order_by=[TicketShipment.departed_at, TicketShipment.id],
        ),
        attempts=_attempts(db, window, Ticket, TicketAttempt, TicketAttempt.ticket_id),
        notes_per_attempt=_counts(
            db, window, Ticket, WorkNote.ticket_id, WorkNote.ticket_attempt_id
        ),
        sub_engineers=_sub_engineers(db, window, Ticket, SubEngineer, SubEngineer.ticket_id),
        engineers=_related(
            db, window, Ticket, TicketEngineer.ticket_id,
            TicketEngineer.engineer_id, TicketEngineer.added_at,
            order_by=[TicketEngineer.added_at, TicketEngineer.id],
        ),
        events={
            ticket_id: [_Event(e.event_type, e.from_status, e.to_status, e.note, e.created_at)
                        for e in rows]
            for ticket_id, rows in events.items()
        },
        resolutions=_resolutions(db, window, Ticket, Resolution, Resolution.ticket_id),
    )


def _close_cells(ticket: Ticket) -> List[Any]:
    """Closed at, Close type, Force-close reason.

    Closed at is the moment the ticket really closed, from its history. A
    ticket closed before that history existed falls back to the SLA report's
    best estimate."""
    if ticket.status != TicketStatus.CLOSED.value:
        return [None, None, None]
    closing = [e for e in ticket.events if e.closes_ticket]
    forced = [e for e in closing if e.event_type == _FORCE_CLOSED]
    return [
        closing[-1].created_at if closing else _closed_at(ticket),
        "Force-closed" if forced else "Normal",
        forced[-1].note if forced else None,
    ]


def _ticket_cells(
    t: Ticket, x: _TicketExtras, book: ReportWorkbook, charges: Dict[str, Any], now: datetime
) -> List[Any]:
    """One row of the Tickets sheet, in TICKET_COLUMNS order."""
    name = x.names.get
    subs = x.sub_engineers.get(t.id, [])
    shipments = x.shipments.get(t.id, [])
    resolving = resolution_seconds(t)
    # The SLA calculation is the Reports page's own, including its closing
    # time, so "Escalated" always agrees with that page.
    breaches = _ticket_breaches(t, _closed_at(t), now)
    earliest = min(breaches, key=lambda b: b["stage"])["label"] if breaches else None
    return [
        t.reference,
        t.created_at,
        book.label("ticket status", t.status),
        yes_no(t.on_hold),
        t.hold_reason,
        t.held_at,
        book.label("service type", t.service_type),
        book.label("severity", t.severity),
        book.label("warranty status", t.warranty_status),
        t.business_name,
        t.business_type,
        t.contact_name,
        t.contact_person_profile,
        t.phone,
        t.email,
        *_address_cells(t),
        t.product_category,
        t.serial_number,
        t.issue_category,
        t.description,
        t.preferred_contact_time,
        name(t.raised_by_id) if t.raised_by_id else "Customer (web form)",
        name(t.sales_rep_id),
        name(t.acknowledged_by_id),
        t.acknowledged_at,
        name(t.assigned_by_id),
        name(t.assigned_engineer_id),
        t.assigned_at,
        _joined_names(name(e.engineer_id) for e in x.engineers.get(t.id, [])),
        _joined_names(s.name for s in subs),
        t.accepted_at,
        t.resolving_started_at,
        len(x.attempts.get(t.id, [])),
        t.resolved_at,
        t.resolution_summary,
        None if resolving is None else round(resolving / 3600, 1),
        *_sign_off_cells(t.resolution, subs),
        *_close_cells(t),
        t.third_party_device_name,
        t.third_party_issue_info,
        t.third_party_ticket_ref,
        charges["service_fee_inr"],
        charges["spares_billable_total_inr"],
        t.amount_due_inr,
        t.amount_collected_inr,
        t.amount_pending_inr,
        book.label("payment status", t.payment_status) or "Not tracked",
        t.payment_collected_at,
        name(t.payment_collected_by_id),
        t.payment_verified_at,
        name(t.payment_verified_by_id),
        _fee_total(subs),
        len(shipments),
        sum(1 for s in shipments if s.delivered_at is None),
        yes_no(breaches),
        earliest,
        t.updated_at,
    ]


def _spare_rows(lines: Sequence[_TicketLine], x: _TicketExtras) -> Iterator[Sequence[Any]]:
    for line in lines:
        for s in x.spares.pop(line.id, []):
            yield (
                *line.key, s.name, yes_no(s.catalog_id is not None), s.quantity,
                s.unit_price_inr, int(s.unit_price_inr) * int(s.quantity),
                yes_no(line.spares_billed), s.created_at, x.names.get(s.created_by_user_id),
            )


def _shipment_items(db: Session, window: ReportWindow) -> Dict[int, str]:
    """What each shipment holds, as "name × quantity; …", by shipment id."""
    stmt = _in_window(
        select(TicketShipmentItem.shipment_id, TicketShipmentItem.name, TicketShipmentItem.quantity)
        .join(TicketShipment, TicketShipment.id == TicketShipmentItem.shipment_id)
        .join(Ticket, Ticket.id == TicketShipment.ticket_id),
        Ticket, window,
    ).order_by(TicketShipmentItem.created_at, TicketShipmentItem.id)
    items: Dict[int, List[str]] = defaultdict(list)
    for item in db.execute(stmt.execution_options(yield_per=_STREAM_BATCH)):
        items[item.shipment_id].append(f"{item.name} × {item.quantity}")
    return {shipment_id: "; ".join(parts) for shipment_id, parts in items.items()}


def _shipment_rows(
    lines: Sequence[_TicketLine], x: _TicketExtras, items: Dict[int, str]
) -> Iterator[Sequence[Any]]:
    for line in lines:
        for s in x.shipments.pop(line.id, []):
            yield (
                *line.key, s.courier_name, s.tracking_id,
                items.get(s.id), s.departed_at, s.delivered_at,
                _days(s.departed_at, s.delivered_at),
            )


def _ticket_attempt_rows(
    lines: Sequence[_TicketLine], x: _TicketExtras
) -> Iterator[Sequence[Any]]:
    for line in lines:
        for a in x.attempts.pop(line.id, []):
            yield (*line.key, *_attempt_cells(a, x.names), x.notes_per_attempt.get(a.id, 0))


def _engineer_rows(lines: Sequence[_TicketLine], x: _TicketExtras) -> Iterator[Sequence[Any]]:
    for line in lines:
        if line.engineer:
            yield (*line.key, line.engineer, "Primary engineer", None, None, None, line.assigned_at)
        for e in x.engineers.pop(line.id, []):
            yield (*line.key, x.names.get(e.engineer_id), "Additional engineer",
                   None, None, None, e.added_at)
        for s in x.sub_engineers.pop(line.id, []):
            yield (*line.key, s.name, "Sub-engineer", s.phone, s.location, s.fee_inr, s.created_at)


def build_ticket_report(db: Session, window: ReportWindow, user: User) -> ReportFile:
    """The ticket workbook: every non-cancelled ticket created in the window."""
    now = datetime.now(timezone.utc)
    book = ReportWorkbook()
    extras = _load_ticket_extras(db, window)
    # Held for the whole build: the SLA calculation reads the people on a
    # ticket, and finds them already loaded instead of querying for each one.
    staff = db.execute(select(User)).scalars().all()
    lines: List[_TicketLine] = []

    def ticket_rows() -> Iterator[Sequence[Any]]:
        for t in _stream(db, Ticket, window):
            # Give the ticket its related rows, so the existing billing and SLA
            # code can run on it without loading them again.
            set_committed_value(t, "spares", extras.spares.get(t.id, []))
            set_committed_value(t, "events", extras.events.pop(t.id, []))
            set_committed_value(t, "resolution", extras.resolutions.pop(t.id, None))
            charges = compute_charges(t)
            lines.append(_TicketLine(
                id=t.id,
                key=(t.reference, t.business_name),
                spares_billed=any(i["billable"] for i in charges["items"]),
                engineer=extras.names.get(t.assigned_engineer_id),
                assigned_at=t.assigned_at,
            ))
            yield _ticket_cells(t, extras, book, charges, now)

    count = book.add_sheet("Tickets", TICKET_COLUMNS, ticket_rows())
    del staff
    book.add_sheet("Spares and charges", SPARE_COLUMNS, _spare_rows(lines, extras))
    book.add_sheet("Shipments", SHIPMENT_COLUMNS,
                   _shipment_rows(lines, extras, _shipment_items(db, window)))
    book.add_sheet("Attempts", TICKET_ATTEMPT_COLUMNS, _ticket_attempt_rows(lines, extras))
    book.add_sheet("Engineers and sub-engineers", ENGINEER_COLUMNS, _engineer_rows(lines, extras))
    _add_report_info(book, "Ticket report", window, user, now,
                     ["Cancelled tickets are excluded", _CURRENCY_NOTE])
    return ReportFile(
        book.finish(), f"SKPOS-Tickets_{window.date_from}_to_{window.date_to}.xlsx", count
    )


# --------------------------------------------------------------------------- #
# Installation report
# --------------------------------------------------------------------------- #

_INSTALLATION_KEY = [
    Column("Installation reference", width=20), Column("Business name", width=32)
]

INSTALLATION_COLUMNS: List[Column] = [
    Column("Installation reference", width=20),
    Column("Created at", DT),
    Column("Status"),
    Column("On hold"),
    Column("Hold reason", LT, 40),
    Column("Business name", width=32),
    Column("Business category"),
    Column("Contact name", width=24),
    Column("Phone"),
    Column("Email", width=30),
    Column("Invoice number"),
    Column("Invoice documents", NUM),
    Column("Products for installation", LT, 48),
    Column("Expected installation date", DAY),
    *_ADDRESS_COLUMNS,
    Column("Created by", width=24),
    Column("Sales rep", width=24),
    Column("Assigned by", width=24),
    Column("Assigned engineer", width=24),
    Column("Assigned at", DT),
    Column("Sub-engineers", width=32),
    Column("Sub-engineer fees (₹, internal)", INR),
    Column("Attempts", NUM),
    Column("First attempt started at", DT),
    Column("Completed at", DT),
    *_SIGN_OFF_COLUMNS,
    Column("Closed at", DT),
    Column("Days from created to closed", DEC1),
    Column("Days late against expected date", NUM),
    Column("Last updated at", DT),
]
INSTALLATION_ATTEMPT_COLUMNS = [*_INSTALLATION_KEY, *_ATTEMPT_COLUMNS]
SUB_ENGINEER_COLUMNS = [
    *_INSTALLATION_KEY,
    Column("Name", width=24),
    Column("Phone"),
    Column("Location"),
    Column("Fee (₹, internal)", INR),
    Column("Added at", DT),
]


def build_installation_report(db: Session, window: ReportWindow, user: User) -> ReportFile:
    """The installation workbook: every installation created in the window."""
    now = datetime.now(timezone.utc)
    book = ReportWorkbook()
    parent = Installation
    names = _names(db)
    attempts = _attempts(
        db, window, parent, InstallationAttempt, InstallationAttempt.installation_id
    )
    subs_by_id = _sub_engineers(
        db, window, parent, InstallationSubEngineer, InstallationSubEngineer.installation_id
    )
    resolutions = _resolutions(
        db, window, parent, InstallationResolution, InstallationResolution.installation_id
    )
    doc_key = InstallationInvoiceDocument.installation_id
    documents = _counts(db, window, parent, doc_key, doc_key)
    keys: List[Tuple[int, Tuple[str, str]]] = []

    def installation_rows() -> Iterator[Sequence[Any]]:
        for i in _stream(db, parent, window):
            keys.append((i.id, (i.reference, i.business_name)))
            subs = subs_by_id.get(i.id, [])
            visits = attempts.get(i.id, [])
            closed_at = i.closed_at if i.status == InstallationStatus.CLOSED.value else None
            days_late = None
            if closed_at and i.expected_installation_date:
                days_late = (_aware(closed_at).astimezone(IST).date() - i.expected_installation_date).days
            yield [
                i.reference,
                i.created_at,
                book.label("installation status", i.status),
                yes_no(i.on_hold),
                i.hold_reason,
                i.business_name,
                i.business_category,
                i.contact_name,
                i.phone,
                i.email,
                i.invoice_number,
                # Startup copies the old single document into the documents
                # table and keeps the old column, so it only counts when the
                # table has nothing. Otherwise one document would count twice.
                documents.get(i.id) or int(bool(i.invoice_document_storage_key)),
                i.products_for_installation,
                i.expected_installation_date,
                *_address_cells(i),
                names.get(i.created_by_id),
                names.get(i.sales_rep_id),
                names.get(i.assigned_by_id),
                names.get(i.assigned_engineer_id),
                i.assigned_at,
                _joined_names(s.name for s in subs),
                _fee_total(subs),
                len(visits),
                min((_aware(a.started_at) for a in visits), default=None),
                i.completed_at,
                *_sign_off_cells(resolutions.get(i.id), subs),
                closed_at,
                _days(i.created_at, closed_at),
                days_late,
                i.updated_at,
            ]

    count = book.add_sheet("Installations", INSTALLATION_COLUMNS, installation_rows())
    book.add_sheet("Attempts", INSTALLATION_ATTEMPT_COLUMNS, (
        (*key, *_attempt_cells(a, names)) for i, key in keys for a in attempts.get(i, [])
    ))
    book.add_sheet("Sub-engineers", SUB_ENGINEER_COLUMNS, (
        (*key, s.name, s.phone, s.location, s.fee_inr, s.created_at)
        for i, key in keys for s in subs_by_id.get(i, [])
    ))
    _add_report_info(book, "Installation report", window, user, now, [_CURRENCY_NOTE])
    return ReportFile(
        book.finish(), f"SKPOS-Installations_{window.date_from}_to_{window.date_to}.xlsx", count
    )
