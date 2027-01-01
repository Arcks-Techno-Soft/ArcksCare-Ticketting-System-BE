"""Analytics "Repeat businesses": the products of each business, and the ticket
list they open, which must hold exactly the tickets that were counted."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime.now(timezone.utc)
TODAY = NOW.astimezone(IST).date()
SHOP = 'ಶ್ರೀ Stores & "Sons" / O\'Neil + 50% #1'


def _ticket(n, business, product, created_at=None, **fields):
    from app.models.ticket import Ticket

    return Ticket(**{**dict(
        reference=f"SKP-TEST-{n}", business_name=business, contact_name="C",
        phone="9000000000", business_type="Retail", address_line1="A",
        city="Bengaluru", state="KA", pincode="560001", product_category=product,
        issue_category="Other", description="d", status="OPEN",
        created_at=created_at or NOW - timedelta(days=1),
    ), **fields})


@pytest.fixture
def env():
    """(client, Session, engine, sign_in) on an in-memory database."""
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
        for uid, role in ((1, "MANAGER"), (2, "ENGINEER")):
            db.add(User(id=uid, username=role.lower(), name=role, role=role,
                        password_hash="x", active=True))
        db.commit()
    current = {"id": 1}

    def _db():
        with Session() as db:
            yield db

    def _user():
        with Session() as db:
            u = db.get(User, current["id"])
            db.expunge(u)
            return u

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _user
    try:
        yield TestClient(app), Session, engine, lambda uid: current.update(id=uid)
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


def _add(Session, *tickets):
    with Session() as db:
        db.add_all(tickets)
        db.commit()


def _analytics(client, **params):
    res = client.get("/api/v1/admin/analytics", params=params or {"days": 30})
    assert res.status_code == 200, res.text
    return res.json()


def _business(data, name):
    return next(b for b in data["repeat_businesses"] if b["business_name"] == name)


def _opened(client, data, business, product=None, **extra):
    """(list total, All count) of the ticket page a link opens."""
    params = {"business_name": business, "created_at_from": data["window_start_at"],
              "created_at_to": data["window_end_at"], **extra}
    if product is not None:
        params["product"] = product["product"] if product["product"] is not None else None
        params["product_missing"] = "true" if product["product"] is None else None
    params = {k: v for k, v in params.items() if v is not None}
    listed = client.get("/api/v1/admin/tickets", params=params)
    counts = client.get("/api/v1/admin/tickets/counts", params=params)
    assert listed.status_code == counts.status_code == 200, listed.text + counts.text
    return listed.json()["total"], counts.json()["total"]


def _check_links(client, data, name):
    b = _business(data, name)
    assert sum(p["tickets"] for p in b["products"]) == b["tickets"]
    for p in b["products"]:
        assert _opened(client, data, name, p) == (p["tickets"], p["tickets"]), p
    assert _opened(client, data, name) == (b["tickets"], b["tickets"])
    assert _opened(client, data, name, cohort="open") == (b["open_now"], b["open_now"])
    return b


def test_products_are_listed_most_tickets_first(env):
    client, Session, _, _ = env
    names = ["Printer", "POS", "POS", "Kiosk", "", "  ", "", "Not specified"]
    _add(Session, *[_ticket(n, SHOP, p) for n, p in enumerate(names)])
    b = _check_links(client, _analytics(client), SHOP)
    assert b["products"] == [
        {"product": None, "tickets": 3},
        {"product": "POS", "tickets": 2},
        {"product": "Kiosk", "tickets": 1},
        {"product": "Not specified", "tickets": 1},
        {"product": "Printer", "tickets": 1},
    ]


@pytest.mark.parametrize("days", [7, 30, 90, 365, None])
def test_opened_list_matches_the_count_at_both_ends_of_the_range(env, days):
    client, Session, _, _ = env
    if days:
        now = datetime.now(timezone.utc)  # not NOW: the range ends when the request runs
        start, end, params = now - timedelta(days=days), now, {"days": days}
    else:
        first = TODAY - timedelta(days=1095)
        start = datetime(first.year, first.month, first.day, tzinfo=IST)
        end = datetime(TODAY.year, TODAY.month, TODAY.day, tzinfo=IST) + timedelta(days=1)
        params = {"date_from": str(first), "date_to": str(TODAY)}
    minute, hour = timedelta(minutes=1), timedelta(hours=1)
    utc = [t.astimezone(timezone.utc) for t in
           (start - hour, start - minute, start + minute, start + hour, end - minute)]
    _add(Session, *[_ticket(n, SHOP, "POS", t) for n, t in enumerate(utc)])
    assert _check_links(client, _analytics(client, **params), SHOP)["tickets"] == 3


def test_similar_names_held_and_deleted_tickets(env):
    client, Session, _, _ = env
    rows = [("ABC Store", {}), ("ABC Store", {"held_at": NOW}), ("ABC Store", {"status": "CLOSED"}),
            ("ABC Store", {"deleted_at": NOW}), ("Abc Store", {}), ("Abc Store", {}),
            ("ABC Store 2", {}), ("ABC Store 2", {})]
    _add(Session, *[_ticket(n, name, "POS", **f) for n, (name, f) in enumerate(rows)])
    data = _analytics(client)
    got = {n: _check_links(client, data, n) for n in ("ABC Store", "Abc Store", "ABC Store 2")}
    assert [b["tickets"] for b in got.values()] == [3, 2, 2]
    assert got["ABC Store"]["open_now"] == 1


def test_an_engineer_sees_only_their_own_tickets_with_the_same_link(env):
    client, Session, _, sign_in = env
    _add(Session, _ticket(1, SHOP, "POS"), _ticket(2, SHOP, "POS", assigned_engineer_id=2))
    data = _analytics(client)
    product = _business(data, SHOP)["products"][0]
    assert _opened(client, data, SHOP, product) == (2, 2)
    sign_in(2)
    assert _opened(client, data, SHOP, product) == (1, 1)
    assert client.get("/api/v1/admin/analytics").status_code == 403


def test_a_range_from_year_one_can_be_opened(env):
    client, Session, _, _ = env
    _add(Session, _ticket(1, SHOP, "POS"), _ticket(2, SHOP, "POS"))
    data = _analytics(client, date_from="0001-01-01", date_to="9999-12-31")
    assert _check_links(client, data, SHOP)["tickets"] == 2


def test_more_businesses_need_no_more_queries(env):
    client, Session, engine, _ = env
    queries = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))

    def count():
        queries.clear()
        _analytics(client)
        return len(queries)

    _add(Session, _ticket(1, SHOP, "POS"), _ticket(2, SHOP, "Printer"))
    few = count()
    _add(Session, *[_ticket(10 + n, f"Biz {n % 20}", f"P{n % 3}") for n in range(80)])
    assert count() == few
