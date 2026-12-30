"""CR-001 Excel reports: access, dates and contents of both workbooks
(FR-RPT-05 to FR-RPT-15). Runs the real API on a throwaway database file."""
import logging
from datetime import date, datetime, timedelta, timezone
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

IST = timezone(timedelta(hours=5, minutes=30))
TODAY = datetime.now(IST).date()
DAY = TODAY - timedelta(days=10)  # the day most test records belong to
BASE = "/api/v1/admin/reports"
KANNADA = 'ಶ್ರೀ ಸ್ಟೋರ್, "MG" ₹500\nsecond line'

TICKET_HEADERS = """Ticket reference|Created at|Status|On hold|Hold reason|Held since|Service type
Severity|Warranty status|Business name|Business type|Contact name|Contact role|Phone|Email
Address line 1|Address line 2|Address line 3|City|State|Pincode|Latitude|Longitude|Product category
Serial number|Issue category|Description|Preferred contact time|Raised by|Sales rep|Acknowledged by
Acknowledged at|Assigned by|Assigned engineer|Assigned at|Additional engineers|Sub-engineers
Accepted at|Work started at|Attempts|Resolved at|Resolution summary|Resolution time (hours)
Customer signer name|Customer signed at|Signature collected by|Customer photo taken
Service document generated at|Closed at|Close type|Force-close reason|Third-party device name
Third-party issue info|Third-party ticket ref|Service fee (₹)|Spares billed (₹)|Amount due (₹)
Amount collected (₹)|Amount pending (₹)|Payment status|Payment collected at|Payment collected by
Payment verified at|Payment verified by|Sub-engineer fees (₹, internal)|Shipments
Shipments not delivered|Escalated|Earliest SLA breach|Last updated at"""
INSTALLATION_HEADERS = """Installation reference|Created at|Status|On hold|Hold reason|Business name
Business category|Contact name|Phone|Email|Invoice number|Invoice documents|Products for installation
Expected installation date|Address line 1|Address line 2|Address line 3|City|State|Pincode|Latitude
Longitude|Created by|Sales rep|Assigned by|Assigned engineer|Assigned at|Sub-engineers
Sub-engineer fees (₹, internal)|Attempts|First attempt started at|Completed at|Customer signer name
Customer signed at|Signature collected by|Customer photo taken|Service document generated at
Closed at|Days from created to closed|Days late against expected date|Last updated at"""


def _split(headers):
    return headers.replace("\n", "|").split("|")


def ist(day, hour=12, minute=0, second=0):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=IST)


def shown(moment):
    """A timestamp as the Excel cell should hold it: IST, no timezone."""
    return moment.astimezone(IST).replace(tzinfo=None)


class Api:
    def __init__(self, client, Session, engine):
        self.client, self.Session, self.engine = client, Session, engine

    def headers(self, user_id):
        from app.models.user import User
        from app.services.auth import issue_token

        with self.Session() as db:
            token, _ = issue_token(db.get(User, user_id))
        return {"Authorization": f"Bearer {token}"}

    def get(self, kind="tickets", date_from=DAY, date_to=DAY, user_id=1, **params):
        params = {"date_from": str(date_from), "date_to": str(date_to), **params}
        params = {k: v for k, v in params.items() if v is not None}
        headers = self.headers(user_id) if user_id else {}
        return self.client.get(f"{BASE}/{kind}/export", params=params, headers=headers)

    def book(self, *args, **kwargs):
        res = self.get(*args, **kwargs)
        assert res.status_code == 200, res.text
        return load_workbook(BytesIO(res.content))

    def ticket(self, n, **values):
        from app.models.ticket import Ticket

        created = values.pop("created_at", ist(DAY))
        related = {k: values.pop(k) for k in list(values)
                   if k in ("events", "resolution", "spares", "shipments", "attempts",
                            "sub_engineers", "additional_engineers", "work_notes")}
        fields = dict(
            reference=f"T-{n}", business_name=f"Shop {n}", contact_name="Asha", phone="0987654321",
            business_type="Retail", address_line1="1 Test Road", city="Bengaluru",
            state="Karnataka", pincode="012345", product_category="POS", issue_category="Other",
            serial_number="123456789012345678", description="Printer stopped",
            created_at=created.astimezone(timezone.utc), service_fee_inr=0,
        )
        with self.Session() as db:
            t = Ticket(**(fields | values), **related)
            db.add(t)
            db.commit()
            return t.id

    def installation(self, n, **values):
        from app.models.installation import Installation

        fields = dict(
            reference=f"I-{n}", business_name=f"Site {n}", business_category="Retail",
            contact_name="Asha", phone="0987654321", invoice_number="0042",
            created_at=ist(DAY).astimezone(timezone.utc),
        )
        with self.Session() as db:
            i = Installation(**(fields | values))
            db.add(i)
            db.commit()
            return i.id


@pytest.fixture
def api(tmp_path):
    from app.database import Base, get_db
    from app.main import app
    from app.models.user import User

    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)  # same as the app
    with Session() as db:
        for i, role in enumerate(("MANAGER", "ADMIN", "SUPER_ADMIN", "ENGINEER", "SALES"), 1):
            db.add(User(id=i, username=f"u{i}", name=f"{role.title()} Person", role=role,
                        password_hash="x", active=True))
        db.commit()

    def _db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = _db
    yield Api(TestClient(app), Session, engine)
    app.dependency_overrides.clear()
    engine.dispose()


def rows(book, sheet):
    """A sheet's data rows as dicts by header."""
    head, *data = book[sheet].iter_rows(values_only=True)
    return [dict(zip(head, r)) for r in data]


# ------------------------------- access --------------------------------- #

@pytest.mark.parametrize("kind", ["tickets", "installations"])
def test_only_manager_and_above_can_download(api, kind):
    assert [api.get(kind, user_id=u).status_code for u in (1, 2, 3, 4, 5)] == [200, 200, 200, 403, 403]


@pytest.mark.parametrize("kind", ["tickets", "installations"])
def test_no_token_or_an_expired_one_gets_401(api, kind, monkeypatch):
    import jwt

    from app.config import get_settings

    assert api.get(kind, user_id=None).status_code == 401
    good = api.headers(1)["Authorization"].split()[1]
    claims = jwt.decode(good, options={"verify_signature": False}) | {"exp": 1}
    settings = get_settings()
    old = jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    res = api.client.get(f"{BASE}/{kind}/export", params={"date_from": DAY, "date_to": DAY},
                         headers={"Authorization": f"Bearer {old}"})
    assert res.status_code == 401


# -------------------------------- dates --------------------------------- #

@pytest.mark.parametrize("kind", ["tickets", "installations"])
def test_date_rules(api, kind):
    for bad in ({"date_from": "2026-13-01"}, {"date_from": "yesterday"}):
        assert api.get(kind, **bad).status_code == 422
    headers = api.headers(1)
    missing = api.client.get(f"{BASE}/{kind}/export", params={"date_from": str(DAY)}, headers=headers)
    assert missing.status_code == 422
    for start, end, message in (
        (DAY, DAY - timedelta(days=1), "To date can’t be before From date"),
        (DAY, TODAY + timedelta(days=1), "To date can’t be in the future"),
        (TODAY - timedelta(days=366), TODAY, "Choose a range of 366 days or less"),
    ):
        res = api.get(kind, start, end)
        assert (res.status_code, res.json()) == (400, {"detail": message})
    assert api.get(kind, TODAY - timedelta(days=365), TODAY).status_code == 200


def test_window_is_whole_ist_days_oldest_first_without_cancelled(api):
    api.ticket("late", created_at=ist(DAY, 23, 55))
    api.ticket("early", created_at=ist(DAY, 0, 5))
    api.ticket("midnight", created_at=ist(DAY, 0, 0))
    api.ticket("next", created_at=ist(DAY + timedelta(days=1), 0, 0))
    api.ticket("before", created_at=ist(DAY - timedelta(days=1), 23, 59, 59))
    api.ticket("cancelled", deleted_at=datetime.now(timezone.utc))
    book = api.book()
    assert [r["Ticket reference"] for r in rows(book, "Tickets")] == ["T-midnight", "T-early", "T-late"]
    assert rows(book, "Tickets")[1]["Created at"] == shown(ist(DAY, 0, 5))
    everything = [c for ws in book for r in ws.iter_rows(values_only=True) for c in r]
    assert "T-cancelled" not in everything
    assert "Cancelled tickets are excluded" in everything


# ------------------------------- response ------------------------------- #

def test_response_headers_and_empty_report(api):
    res = api.get()
    assert res.headers["content-type"] == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert res.headers["content-disposition"] == (
        f'attachment; filename="SKPOS-Tickets_{DAY}_to_{DAY}.xlsx"')
    assert res.headers["x-report-row-count"] == "0"
    assert res.headers["cache-control"] == "no-store"
    exposed = {h.strip() for h in res.headers["access-control-expose-headers"].split(",")}
    assert {"Content-Disposition", "X-Report-Row-Count"} <= exposed
    assert int(res.headers["content-length"]) == len(res.content)
    book = load_workbook(BytesIO(res.content))
    assert [c.value for c in book["Tickets"][1]] == _split(TICKET_HEADERS)
    assert book["Tickets"].max_row == 1

    res = api.get("installations")
    assert f'"SKPOS-Installations_{DAY}_to_{DAY}.xlsx"' in res.headers["content-disposition"]


def test_browser_can_read_the_headers(api):
    from app.config import get_settings

    res = api.client.get(f"{BASE}/tickets/export", params={"date_from": DAY, "date_to": DAY},
                         headers=api.headers(1) | {"Origin": get_settings().cors_origins_list[0]})
    exposed = res.headers["access-control-expose-headers"]
    assert "Content-Disposition" in exposed and "X-Report-Row-Count" in exposed


def test_one_log_line_per_request_without_customer_data(api, caplog):
    api.ticket("1", business_name="Secret Shop")
    with caplog.at_level(logging.INFO, logger="skposcare"):
        api.get()
        api.get(date_from=DAY + timedelta(days=1), date_to=DAY)
    lines = [r.getMessage() for r in caplog.records if "Report download" in r.getMessage()]
    assert len(lines) == 2
    for part in ("user_id=1", "role=MANAGER", "type=tickets", f"from={DAY}", f"to={DAY}",
                 "rows=1", "duration_ms=", "outcome=ok"):
        assert part in lines[0]
    assert "outcome=rejected" in lines[1]
    assert "Secret" not in caplog.text and "0987654321" not in caplog.text


def test_nothing_is_written_to_disk(api, monkeypatch):
    import tempfile

    def refuse(*_, **__):
        raise AssertionError("the report must be built in memory")

    api.ticket("1")
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", refuse)
    monkeypatch.setattr("openpyxl.worksheet._writer.create_temporary_file", refuse)
    assert api.get().status_code == 200


def test_number_of_queries_does_not_grow_with_tickets(api):
    from app.models.spare import TicketSpare
    from app.models.ticket import TicketAttempt

    seen = []
    event.listen(api.engine, "before_cursor_execute", lambda *a: seen.append(a[2]))

    def count():
        seen.clear()
        api.book()
        return len(seen)

    def add(n):
        api.ticket(n, status="ASSIGNED", assigned_engineer_id=4, acknowledged_by_id=1,
                   assigned_by_id=2, sales_rep_id=5, assigned_at=ist(DAY, 13),
                   acknowledged_at=ist(DAY, 12, 5),
                   spares=[TicketSpare(name="Cable", unit_price_inr=10)],
                   attempts=[TicketAttempt(attempt_number=1, started_by_id=4)])

    add(0)
    one = count()
    for n in range(1, 12):
        add(n)
    assert count() == one


# --------------------------- ticket contents ---------------------------- #

def full_ticket(api):
    """A closed, billed ticket with two of everything."""
    from app.models.resolution import Resolution
    from app.models.shipment import TicketShipment, TicketShipmentItem
    from app.models.spare import TicketSpare
    from app.models.sub_engineer import SubEngineer
    from app.models.ticket import Ticket, TicketAttempt, TicketEvent, WorkNote
    from app.models.ticket_engineer import TicketEngineer

    at = lambda h, m=0: ist(DAY, h, m).astimezone(timezone.utc)  # noqa: E731
    ticket_id = api.ticket(
        "full", business_name=KANNADA, created_at=ist(DAY, 9), status="CLOSED",
        warranty_status="OUT_OF_WARRANTY", severity="CRITICAL", raised_by_id=4, sales_rep_id=5,
        acknowledged_by_id=1, acknowledged_at=at(9, 5), assigned_by_id=2, assigned_engineer_id=4,
        assigned_at=at(9, 10), accepted_at=at(9, 20), resolving_started_at=at(12),
        resolved_at=at(13, 30), resolution_summary="Fixed", service_fee_inr=500,
        payment_status="VERIFIED", payment_amount_inr=1000, payment_collected_by_id=4,
        payment_verified_by_id=2, latitude=12.971599, longitude=77.594566,
        spares=[TicketSpare(name="Cable", unit_price_inr=150, quantity=2, created_by_user_id=4),
                TicketSpare(name="Roller", unit_price_inr=200, quantity=1)],
        shipments=[
            TicketShipment(courier_name="A", departed_at=at(10), delivered_at=at(22),
                           items=[TicketShipmentItem(name="Cable", quantity=2),
                                  TicketShipmentItem(name="Roller", quantity=1)]),
            TicketShipment(courier_name="B", tracking_id="=B1", departed_at=at(11))],
        attempts=[TicketAttempt(attempt_number=1, started_at=at(12), ended_at=at(12, 45), started_by_id=4),
                  TicketAttempt(attempt_number=2, started_at=at(13))],
        sub_engineers=[SubEngineer(name="Ravi", phone="0911", location="Mysuru", fee_inr=300),
                       SubEngineer(name="Kiran", phone="0922", location="Hassan")],
        additional_engineers=[TicketEngineer(engineer_id=1), TicketEngineer(engineer_id=2)],
        events=[TicketEvent(event_type="RESOLVED", from_status="RESOLVING", to_status="RESOLVED",
                            created_at=at(13, 30)),
                TicketEvent(event_type="CLOSED", from_status="RESOLVED", to_status="CLOSED",
                            created_at=at(18, 15))],
    )
    with api.Session() as db:
        t = db.get(Ticket, ticket_id)
        for _ in range(3):
            db.add(WorkNote(ticket_id=t.id, ticket_attempt_id=t.attempts[0].id, author_id=4, body="n"))
        db.add(Resolution(
            ticket_id=t.id, customer_sign_token="x", customer_sign_token_expires_at=at(20),
            customer_signer_name="Asha", customer_signed_at=at(14),
            signed_by_sub_engineer_id=t.sub_engineers[1].id, customer_photo_storage_key="k",
            pdf_generated_at=at(14, 1)))
        db.commit()


def test_full_ticket_row(api):
    full_ticket(api)
    book = api.book()
    row = rows(book, "Tickets")[0]
    assert list(row) == _split(TICKET_HEADERS) and len(row) == 70
    at = lambda h, m=0: shown(ist(DAY, h, m))  # noqa: E731
    expected = {
        "Business name": KANNADA, "Created at": at(9), "Status": "Closed", "On hold": "No",
        "Service type": "Site visit", "Severity": "Critical", "Warranty status": "Out of warranty",
        "Phone": "0987654321", "Pincode": "012345", "Serial number": "123456789012345678",
        "Latitude": 12.971599, "Raised by": "Engineer Person", "Sales rep": "Sales Person",
        "Acknowledged by": "Manager Person", "Assigned by": "Admin Person",
        "Assigned engineer": "Engineer Person", "Additional engineers": "Manager Person, Admin Person",
        "Sub-engineers": "Ravi, Kiran", "Attempts": 2, "Resolution time (hours)": 1.5,
        "Customer signer name": "Asha", "Customer signed at": at(14), "Signature collected by": "Kiran",
        "Customer photo taken": "Yes", "Service document generated at": at(14, 1),
        # The real closing time, not the 14:01 service document time.
        "Closed at": at(18, 15), "Close type": "Normal", "Force-close reason": None,
        "Service fee (₹)": 500, "Spares billed (₹)": 500, "Amount due (₹)": 1000,
        "Amount collected (₹)": 1000, "Amount pending (₹)": 0, "Payment status": "Verified",
        "Payment collected by": "Engineer Person", "Payment verified by": "Admin Person",
        "Sub-engineer fees (₹, internal)": 300, "Shipments": 2, "Shipments not delivered": 1,
        "Escalated": "Yes", "Earliest SLA breach": "Accept → Start work",
        "Email": None, "Hold reason": None, "Third-party device name": None,
    }
    assert {k: row[k] for k in expected} == expected


def test_other_ticket_sheets(api):
    full_ticket(api)
    book = api.book()
    assert book.sheetnames == ["Tickets", "Spares and charges", "Shipments", "Attempts",
                               "Engineers and sub-engineers", "Report info"]
    table = lambda name: [r[2:] for r in book[name].iter_rows(values_only=True)]  # noqa: E731
    head, cable, roller = table("Spares and charges")
    assert head == ("Item", "From catalogue", "Quantity", "Unit price (₹)", "Line total (₹)",
                    "Billed to customer", "Added at", "Added by")
    assert cable[:6] == ("Cable", "No", 2, 150, 300, "Yes") and cable[7] == "Engineer Person"
    head, first, second = table("Shipments")
    assert head == ("Courier", "Tracking ID", "Items", "Departed at", "Delivered at", "Days in transit")
    assert first == ("A", None, "Cable × 2; Roller × 1", shown(ist(DAY, 10)), shown(ist(DAY, 22)), 0.5)
    assert second == ("B", "=B1", None, shown(ist(DAY, 11)), None, None)
    head, first, second = table("Attempts")
    assert head == ("Attempt number", "Started at", "Ended at", "Duration (minutes)", "Started by",
                    "Notes in attempt")
    assert (first[0], first[3:]) == (1, (45, "Engineer Person", 3))
    assert second[2:] == (None, None, None, 0)
    head, *people = table("Engineers and sub-engineers")
    assert head == ("Person", "Role on ticket", "Phone", "Location", "Fee (₹, internal)", "Added at")
    assert [p[:5] for p in people] == [
        ("Engineer Person", "Primary engineer", None, None, None),
        ("Manager Person", "Additional engineer", None, None, None),
        ("Admin Person", "Additional engineer", None, None, None),
        ("Ravi", "Sub-engineer", "0911", "Mysuru", 300),
        ("Kiran", "Sub-engineer", "0922", "Hassan", None)]
    for name in book.sheetnames[:-1]:
        assert all(r[:2] == ("T-full", KANNADA) or name == "Tickets"
                   for r in book[name].iter_rows(min_row=2, values_only=True))

    info = [r for r in book["Report info"].iter_rows(min_row=2, values_only=True)]
    facts = dict(info)
    assert facts["Report name"] == "Ticket report"
    assert facts["Date range"] == f"{DAY:%d-%b-%Y} to {DAY:%d-%b-%Y}"
    assert facts["Date range basis"] == "Created date, IST"
    assert facts["Generated by"] == "Manager Person (Manager)"
    assert abs(facts["Generated at (IST)"] - shown(datetime.now(IST))) < timedelta(minutes=2)
    for name in book.sheetnames[:-1]:
        assert facts[f"Rows in {name}"] == book[name].max_row - 1
    assert [v for k, v in info if k == "Note"] == [
        "Cancelled tickets are excluded", "Amounts are in Indian rupees as charged, GST included"]


def test_covered_ticket_bills_no_spares_and_blank_payment_is_not_tracked(api):
    from app.models.spare import TicketSpare

    api.ticket("amc", warranty_status="AMC", service_fee_inr=100, payment_status=None,
               spares=[TicketSpare(name="Cable", unit_price_inr=150, quantity=2)])
    book = api.book()
    row = rows(book, "Tickets")[0]
    assert (row["Spares billed (₹)"], row["Amount due (₹)"], row["Payment status"]) == (0, 100, "Not tracked")
    assert (row["Raised by"], row["Closed at"], row["Close type"]) == ("Customer (web form)", None, None)
    assert rows(book, "Spares and charges")[0]["Billed to customer"] == "No"


def test_closed_at_for_forced_remote_and_old_tickets(api):
    from app.models.ticket import TicketEvent

    ev = lambda kind, hour, **k: TicketEvent(  # noqa: E731
        event_type=kind, to_status="CLOSED", from_status="RESOLVING",
        created_at=ist(DAY, hour).astimezone(timezone.utc), **k)
    api.ticket("forced", status="CLOSED", events=[ev("FORCE_CLOSED", 15, note="Duplicate")])
    # A remote ticket closes on its RESOLVED event, with no CLOSED one.
    api.ticket("remote", status="CLOSED", service_type="REMOTE_SUPPORT", events=[ev("RESOLVED", 16)])
    api.ticket("old", status="CLOSED", service_type="REMOTE_SUPPORT", resolved_at=ist(DAY, 17).astimezone(timezone.utc))
    got = {r["Ticket reference"]: (r["Closed at"], r["Close type"], r["Force-close reason"])
           for r in rows(api.book(), "Tickets")}
    assert got == {
        "T-forced": (shown(ist(DAY, 15)), "Force-closed", "Duplicate"),
        "T-remote": (shown(ist(DAY, 16)), "Normal", None),
        "T-old": (shown(ist(DAY, 17)), "Normal", None),
    }


def test_escalation_matches_the_reports_page(api):
    full_ticket(api)
    api.ticket("fresh", created_at=ist(DAY, 9), acknowledged_at=ist(DAY, 9, 5).astimezone(timezone.utc),
               assigned_at=ist(DAY, 9, 6).astimezone(timezone.utc))
    page = api.client.get(f"{BASE}/tickets", params={"date_from": DAY, "date_to": DAY},
                          headers=api.headers(1)).json()
    stages = {s["stage"]: s["label"] for s in page["stages"]}
    expected = {r["reference"]: ("Yes" if r["escalated"] else "No", stages.get(r["earliest_breach_stage"]))
                for r in page["rows"]}
    got = {r["Ticket reference"]: (r["Escalated"], r["Earliest SLA breach"])
           for r in rows(api.book(), "Tickets")}
    assert got == expected and len(got) == 2


# ----------------------------- cell rules ------------------------------- #

@pytest.mark.parametrize("text", [
    "=1+1", '=HYPERLINK("http://example.com","click")', "+91 98", "-5", "@SUM(A1)",
    "\tTab first", "\rReturn first", "#N/A", "<b> & </b>", "  spaces kept  ", "1E5", "0012"])
def test_customer_text_is_shown_as_typed_and_never_runs(api, text):
    api.ticket("1", business_name=text, description=text * 2)
    sheet = api.book()["Tickets"]
    for column in ("J2", "AA2"):
        assert sheet[column].data_type == "s"
    assert (sheet["J2"].value, sheet["AA2"].value) == (text, text * 2)


def test_characters_excel_refuses_are_dropped(api):
    api.ticket("1", business_name="A\x00B\x0b\ufffeC", description="x" * 40_000)
    row = rows(api.book(), "Tickets")[0]
    assert row["Business name"] == "ABC" and len(row["Description"]) == 32_767


def test_types_formats_and_layout(api):
    full_ticket(api)
    api.ticket("held", held_at=ist(DAY, 15).astimezone(timezone.utc), hold_reason="Waiting")
    book = api.book()
    sheet = book["Tickets"]
    column = {c.value: c.column_letter for c in sheet[1]}
    fmt = lambda name: (sheet[f"{column[name]}2"].data_type, sheet[f"{column[name]}2"].number_format)  # noqa: E731
    assert fmt("Created at") == ("d", "dd-mmm-yyyy hh:mm")
    assert fmt("Amount due (₹)") == ("n", '"₹"#,##0')
    assert fmt("Latitude") == ("n", "0.000000")
    assert fmt("Resolution time (hours)") == ("n", "0.0")
    for name in ("Phone", "Pincode", "Serial number", "Ticket reference"):
        assert fmt(name)[0] == "s"
    assert sheet[f"{column['Description']}2"].alignment.wrap_text
    held = rows(book, "Tickets")[1]
    assert (held["On hold"], held["Hold reason"], held["Held since"]) == ("Yes", "Waiting", shown(ist(DAY, 15)))
    for ws in book:
        assert ws.freeze_panes == "A2"
        assert ws.auto_filter.ref == f"A1:{ws.cell(1, ws.max_column).column_letter}{ws.max_row}"
        assert all(c.font.b for c in ws[1])
        assert all(10 <= d.width <= 60 for d in ws.column_dimensions.values())
        for r in ws.iter_rows(values_only=True):
            assert not {"None", "null", "NaN", "-", ""} & {v for v in r if isinstance(v, str)}


def test_labels_match_the_srs(api):
    from app.services.report_workbook import LABELS

    assert {k: list(v.values()) for k, v in LABELS.items() if k != "role"} == {
        "ticket status": ["Open", "Acknowledged", "Assigned", "Accepted", "Resolving", "Resolved", "Closed"],
        "installation status": ["New", "Assigned", "Completed", "Closed"],
        "service type": ["Site visit", "Remote support", "Third-party support"],
        "severity": ["Low", "Medium", "High", "Critical"],
        "warranty status": ["Unknown", "Under warranty", "Out of warranty", "AMC"],
        "payment status": ["Pending", "Collected (legacy)", "Awaiting verification", "Verified"],
    }


def test_unknown_code_is_kept_and_logged(api, caplog):
    api.ticket("1", severity="URGENT")
    api.ticket("2", severity="URGENT")
    assert rows(api.book(), "Tickets")[0]["Severity"] == "URGENT"
    assert [r.levelname for r in caplog.records if "URGENT" in r.getMessage()] == ["WARNING"]


# ------------------------- installation contents ------------------------ #

def test_installation_report(api):
    from app.models.installation import (
        InstallationAttempt, InstallationInvoiceDocument, InstallationResolution,
        InstallationSubEngineer)

    at = lambda d, h: ist(DAY + timedelta(days=d), h).astimezone(timezone.utc)  # noqa: E731
    doc = lambda key: InstallationInvoiceDocument(  # noqa: E731
        filename="f", content_type="application/pdf", size_bytes=1, storage_url=key)
    installation_id = api.installation(
        "full", status="CLOSED", business_name="=1+1", products_for_installation="POS x 1\nPrinter x 2",
        expected_installation_date=DAY + timedelta(days=1), created_by_id=1, sales_rep_id=5,
        assigned_by_id=2, assigned_engineer_id=4, assigned_at=at(0, 13), completed_at=at(2, 10),
        closed_at=at(3, 0), pincode="012345",
        # The old single document, already copied into the documents table.
        invoice_document_storage_key="a", invoice_documents=[doc("a"), doc("b")],
        attempts=[InstallationAttempt(attempt_number=1, started_at=at(1, 10), ended_at=at(1, 11), started_by_id=4),
                  InstallationAttempt(attempt_number=2, started_at=at(2, 9))],
        sub_engineers=[InstallationSubEngineer(name="Ravi", phone="0911", location="Mysuru", fee_inr=300),
                       InstallationSubEngineer(name="Kiran", phone="0922", location="Hassan", fee_inr=200)])
    with api.Session() as db:
        db.add(InstallationResolution(
            installation_id=installation_id, customer_sign_token="x",
            customer_sign_token_expires_at=at(5, 0), customer_signer_name="Asha",
            customer_signed_at=at(2, 12), signed_by_sub_engineer_id=1, pdf_generated_at=at(2, 13)))
        db.commit()
    api.installation("legacy-doc", invoice_document_storage_key="old")
    api.installation("early", status="CLOSED", closed_at=at(0, 20),
                     expected_installation_date=DAY + timedelta(days=2))
    api.installation("bare")

    book = api.book("installations")
    assert book.sheetnames == ["Installations", "Attempts", "Sub-engineers", "Report info"]
    got = {r["Installation reference"]: r for r in rows(book, "Installations")}
    row = got["I-full"]
    assert list(row) == _split(INSTALLATION_HEADERS) and len(row) == 41
    expected = {
        "Status": "Closed", "Business name": "=1+1", "Phone": "0987654321", "Invoice number": "0042",
        "Invoice documents": 2, "Products for installation": "POS x 1\nPrinter x 2",
        "Expected installation date": datetime.combine(DAY + timedelta(days=1), datetime.min.time()),
        "Pincode": "012345", "Created by": "Manager Person", "Sales rep": "Sales Person",
        "Assigned by": "Admin Person", "Assigned engineer": "Engineer Person",
        "Sub-engineers": "Ravi, Kiran", "Sub-engineer fees (₹, internal)": 500, "Attempts": 2,
        "First attempt started at": shown(at(1, 10)), "Completed at": shown(at(2, 10)),
        "Customer signer name": "Asha", "Signature collected by": "Ravi", "Customer photo taken": "No",
        "Closed at": shown(at(3, 0)), "Days from created to closed": 2.5,
        # 00:00 IST on the third day is still the day before in UTC.
        "Days late against expected date": 2,
    }
    assert {k: row[k] for k in expected} == expected
    assert got["I-early"]["Days late against expected date"] == -2
    assert got["I-legacy-doc"]["Invoice documents"] == 1
    bare = got["I-bare"]
    assert (bare["Status"], bare["Invoice documents"], bare["Closed at"]) == ("New", 0, None)
    assert bare["Days late against expected date"] is None

    attempts = list(book["Attempts"].iter_rows(values_only=True))
    assert attempts[0] == ("Installation reference", "Business name", "Attempt number", "Started at",
                           "Ended at", "Duration (minutes)", "Started by")
    assert attempts[1][2:] == (1, shown(at(1, 10)), shown(at(1, 11)), 60, "Engineer Person")
    people = list(book["Sub-engineers"].iter_rows(values_only=True))
    assert people[0] == ("Installation reference", "Business name", "Name", "Phone", "Location",
                         "Fee (₹, internal)", "Added at")
    assert [p[:6] for p in people[1:]] == [("I-full", "=1+1", "Ravi", "0911", "Mysuru", 300),
                                           ("I-full", "=1+1", "Kiran", "0922", "Hassan", 200)]
    info = list(book["Report info"].iter_rows(values_only=True))
    assert ("Report name", "Installation report") in info and ("Rows in Installations", 4) in info
    assert not any("Cancelled" in str(v) for r in info for v in r)
