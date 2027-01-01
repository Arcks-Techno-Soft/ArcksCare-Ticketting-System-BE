"""The Analytics custom range has no maximum length, and long ranges stay
correct and need no more database queries than short ones."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

IST = timezone(timedelta(hours=5, minutes=30))
TODAY = datetime.now(IST).date()
THREE_YEARS = 3 * 365 + 1
# Days before today on which a test ticket was created, at noon IST.
AGES = (0, 364, 365, THREE_YEARS - 1, THREE_YEARS)


def _ticket(n, age):
    from app.models.spare import TicketSpare
    from app.models.ticket import Ticket

    day = TODAY - timedelta(days=age)
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=IST).astimezone(timezone.utc)
    return Ticket(
        reference=f"SKP-TEST-{n}", business_name="Biz", contact_name="C",
        phone="9000000000", business_type="Retail", address_line1="A",
        city="Bengaluru", state="KA", pincode="560001", product_category="POS",
        issue_category="Other", description="d", status="RESOLVED", created_at=noon,
        resolving_started_at=noon + timedelta(hours=1), resolved_at=noon + timedelta(hours=3),
        warranty_status="OUT_OF_WARRANTY", service_type="SITE_VISIT",
        service_fee_inr=1000, payment_status="PENDING",
        spares=[TicketSpare(name="Part", unit_price_inr=250, quantity=2, created_by_user_id=1)],
    )


@pytest.fixture
def env():
    """(get, Session, engine) on an in-memory database, signed in as a manager."""
    from app.database import Base, get_db
    from app.main import app
    from app.models.user import User
    from app.services.auth import get_current_user

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add(User(id=1, username="manager", name="Manager User", role="MANAGER",
                    password_hash="x", active=True))
        db.add_all([_ticket(n, age) for n, age in enumerate(AGES)])
        db.commit()

    def _db():
        with Session() as db:
            yield db

    def _user():
        with Session() as db:
            u = db.get(User, 1)
            db.expunge(u)
            return u

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _user
    client = TestClient(app)

    def get(date_from=None, date_to=None):
        params = {"date_from": date_from, "date_to": date_to}
        return client.get("/api/v1/admin/analytics",
                          params={k: str(v) for k, v in params.items() if v is not None})

    try:
        yield get, Session, engine
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("days, tickets", [(365, 2), (366, 3), (THREE_YEARS, 4)])
def test_range_of_any_length(env, days, tickets):
    get, _, _ = env
    start = TODAY - timedelta(days=days - 1)
    res = get(start, TODAY)
    assert res.status_code == 200, res.text
    data = res.json()
    assert (data["window_days"], data["window_from"], data["window_to"]) == (
        days, str(start), str(TODAY))
    assert data["kpis"]["window_tickets"] == data["kpis"]["window_resolved"] == tickets
    assert data["revenue"]["billed_inr"] == tickets * 1500

    series = data["tickets_per_day"]
    assert len(series) == len(data["resolution_trend"]) == len(data["installations"]["per_day"]) == days
    assert (series[0]["date"], series[-1]["date"]) == (str(start), str(TODAY))
    assert sum(d["created"] for d in series) == sum(d["resolved"] for d in series) == tickets


def test_from_after_to_is_refused(env):
    get, _, _ = env
    res = get(TODAY, TODAY - timedelta(days=1))
    assert res.status_code == 400
    assert res.json()["detail"] == "date_to must be on or after date_from"


def test_both_dates_are_required(env):
    get, _, _ = env
    assert get(date_from=TODAY).status_code == 400
    assert get(date_to=TODAY).status_code == 400


def test_future_end_date_is_still_accepted(env):
    get, _, _ = env
    res = get(TODAY, TODAY + timedelta(days=30))
    assert res.status_code == 200
    assert res.json()["window_days"] == 31


def test_mistyped_year_keeps_the_daily_lists_short(env):
    get, _, _ = env
    res = get("0001-01-01", "9999-12-31")
    assert res.status_code == 200, res.text
    data = res.json()
    assert (data["window_from"], data["window_to"]) == ("0001-01-01", "9999-12-31")
    assert data["kpis"]["window_tickets"] == len(AGES)
    series = data["tickets_per_day"]
    assert len(series) == THREE_YEARS + 1  # first to last day with a record
    assert sum(d["created"] for d in series) == len(AGES)

    empty = get("0001-01-01", "1900-01-01").json()
    assert len(empty["tickets_per_day"]) == 1


def test_more_tickets_need_no_more_queries(env):
    get, Session, engine = env
    queries = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))

    def count():
        queries.clear()
        assert get(TODAY - timedelta(days=THREE_YEARS - 1), TODAY).status_code == 200
        return len(queries)

    few = count()
    with Session() as db:
        db.add_all([_ticket(100 + n, n) for n in range(60)])
        db.commit()
    assert count() == few
