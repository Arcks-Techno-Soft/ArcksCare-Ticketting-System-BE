"""Force-closing a held ticket ends the hold, the Dashboard and Analytics then
agree, and the one-off script corrects tickets closed before the fix."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

NOW = datetime.now(timezone.utc)
HELD_AT = NOW - timedelta(days=3)


@pytest.fixture
def env(monkeypatch):
    """(client, Session) on an in-memory database, with notifications off."""
    from app.database import Base, get_db
    from app.main import app
    from app.models.ticket import Ticket
    from app.models.user import User
    from app.services import ticket_notify
    from app.services.auth import get_current_user

    monkeypatch.setattr(ticket_notify, "notify_sales_rep_closed", lambda *_: None)
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add(User(id=1, username="manager", name="Manager User", role="MANAGER",
                    password_hash="x", active=True))
        for n in range(1, 5):
            db.add(Ticket(
                reference=f"SKP-TEST-{n}", business_name=f"Biz {n}", contact_name="C",
                phone="9000000000", business_type="Retail", address_line1="A",
                city="Bengaluru", state="KA", pincode="560001",
                product_category="POS", issue_category="Other", description="d",
                status="ASSIGNED", created_at=NOW - timedelta(days=5),
                acknowledged_at=NOW - timedelta(days=5),
                assigned_at=NOW - timedelta(days=3, minutes=5),
            ))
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
    try:
        yield TestClient(app), Session
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


def _post(client, n, action, reason):
    r = client.post(f"/api/v1/admin/tickets/SKP-TEST-{n}/{action}", json={"reason": reason})
    assert r.status_code == 200, r.text
    return r.json()


def _get(db, n):
    from app.models.ticket import Ticket
    return db.query(Ticket).filter(Ticket.reference == f"SKP-TEST-{n}").one()


def _events(db, n, kind):
    return [e for e in _get(db, n).events if e.event_type == kind]


def _make_old_bug(Session, n, deleted=False):
    """A ticket as the old code left it: CLOSED, but still marked as held."""
    from app.models.ticket import TicketEvent
    with Session() as db:
        t = _get(db, n)
        t.status = "CLOSED"
        t.held_at, t.held_by_id, t.hold_reason = HELD_AT, 1, "Waiting for part"
        t.deleted_at = NOW if deleted else None
        db.add(TicketEvent(ticket_id=t.id, actor_user_id=1, event_type="HELD",
                           payload={"reason": "Waiting for part"}, created_at=HELD_AT))
        db.add(TicketEvent(ticket_id=t.id, actor_user_id=1, event_type="FORCE_CLOSED",
                           from_status="ASSIGNED", to_status="CLOSED",
                           created_at=NOW - timedelta(days=2)))
        db.commit()


def _breaches(Session, n, now):
    from app.services.reports import _row
    with Session() as db:
        return _row(_get(db, n), now)["breaches"]


# ----------------------------- force_close ------------------------------ #

def test_force_close_ends_the_hold_and_keeps_its_history(env):
    client, Session = env
    held = _post(client, 1, "hold", "Waiting for part")
    assert held["on_hold"] is True

    closed = _post(client, 1, "force-close", "Customer cancelled")
    assert closed["status"] == "CLOSED"
    assert closed["on_hold"] is False
    assert closed["held_at"] is None and closed["held_by"] is None
    assert closed["hold_reason"] is None

    with Session() as db:
        (held_event,) = _events(db, 1, "HELD")
        assert held_event.payload == {"reason": "Waiting for part"}
        assert held_event.actor_user_id == 1
        (closed_event,) = _events(db, 1, "FORCE_CLOSED")
        previous = closed_event.payload["previous_hold"]
        assert previous["held_at"] and previous["held_by_id"] == 1
        assert previous["reason"] == "Waiting for part"
        assert closed_event.payload["reason"] == "Customer cancelled"
        assert _events(db, 1, "RESUMED") == []


def test_dashboard_and_analytics_agree(env):
    client, Session = env
    from app.services.analytics import compute_analytics
    for n in (1, 2, 3):
        _post(client, n, "hold", "Waiting for part")
    _post(client, 1, "force-close", "Customer cancelled")

    counts = client.get("/api/v1/admin/tickets/counts").json()
    listed = client.get("/api/v1/admin/tickets", params={"on_hold": "true"}).json()
    with Session() as db:
        kpis = compute_analytics(db)["kpis"]
    assert counts["on_hold"] == listed["total"] == kpis["on_hold_tickets"] == 2
    assert counts["by_status"]["CLOSED"] == kpis["closed_tickets"] == 1


def test_force_close_without_a_hold_is_unchanged(env):
    client, Session = env
    assert _post(client, 1, "force-close", "Customer cancelled")["status"] == "CLOSED"
    with Session() as db:
        (event,) = _events(db, 1, "FORCE_CLOSED")
        assert set(event.payload) == {"reason", "pending"}


# ----------------------------- correction script ------------------------ #

def test_dry_run_changes_nothing(env, capsys):
    from scripts.clear_hold_on_closed_tickets import run
    _, Session = env
    _make_old_bug(Session, 1)
    assert run(Session) == 1
    out = capsys.readouterr().out
    assert "SKP-TEST-1" in out and "DRY RUN" in out
    with Session() as db:
        assert _get(db, 1).on_hold is True
        assert _events(db, 1, "HOLD_CLEARED") == []


def test_apply_corrects_only_closed_tickets_and_is_repeatable(env):
    from scripts.clear_hold_on_closed_tickets import run
    client, Session = env
    _make_old_bug(Session, 1)
    _make_old_bug(Session, 2, deleted=True)
    _post(client, 3, "hold", "Shop closed")  # live hold: must survive

    assert run(Session, apply=True) == 2
    assert run(Session, apply=True) == 0
    with Session() as db:
        for n in (1, 2):
            t = _get(db, n)
            assert t.status == "CLOSED"
            assert (t.held_at, t.held_by_id, t.hold_reason) == (None, None, None)
            assert len(_events(db, n, "HELD")) == 1
            (event,) = _events(db, n, "HOLD_CLEARED")  # one, not two
            previous = event.payload["previous_hold"]
            assert previous["held_at"].startswith(HELD_AT.strftime("%Y-%m-%dT%H:%M:%S"))
            assert previous["held_by_id"] == 1
            assert previous["reason"] == "Waiting for part"
        assert _get(db, 2).deleted_at is not None
        live = _get(db, 3)
        assert live.on_hold is True and live.hold_reason == "Shop closed"


def test_sla_numbers_do_not_change(env):
    from scripts.clear_hold_on_closed_tickets import run
    client, Session = env
    later = NOW + timedelta(days=10)
    _make_old_bug(Session, 1)
    before = _breaches(Session, 1, later)
    run(Session, apply=True)
    assert _breaches(Session, 1, later) == before
    # ASSIGNED for 5 minutes before the hold, so stage 3 must not be a breach.
    assert 3 not in [b["stage"] for b in before]

    # The same holds when the fixed force_close clears it.
    _make_old_bug(Session, 2)
    with Session() as db:
        _get(db, 2).status = "ASSIGNED"
        db.commit()
    _post(client, 2, "force-close", "Customer cancelled")
    assert 3 not in [b["stage"] for b in _breaches(Session, 2, later)]
