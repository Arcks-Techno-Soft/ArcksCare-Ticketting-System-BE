"""Fix 6 + 7: soft delete needs a reason, Admins may delete, Super Admins may
restore, and deleted tickets are listed with who / when / why."""
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.schemas.auth import DeleteReasonCode, DeleteTicketRequest


# ----------------------------- request validation ----------------------- #

def test_reason_is_required():
    with pytest.raises(ValidationError):
        DeleteTicketRequest()
    with pytest.raises(ValidationError):
        DeleteTicketRequest(reason="  ")


def test_other_needs_text():
    with pytest.raises(ValidationError):
        DeleteTicketRequest(reason_code="OTHER")
    with pytest.raises(ValidationError):
        DeleteTicketRequest(reason_code="OTHER", reason="ab")
    body = DeleteTicketRequest(reason_code="OTHER", reason="  customer moved  ")
    assert body.reason == "customer moved"


def test_preset_alone_is_enough():
    body = DeleteTicketRequest(reason_code="DUPLICATE")
    assert body.reason_code == DeleteReasonCode.DUPLICATE
    assert body.reason is None


def test_legacy_reason_only_body_becomes_other():
    """What the installed mobile app sends: {"reason": "..."} with no code."""
    body = DeleteTicketRequest(reason="dup ticket")
    assert body.reason_code == DeleteReasonCode.OTHER
    assert body.reason == "dup ticket"


def test_unknown_code_rejected():
    with pytest.raises(ValidationError):
        DeleteTicketRequest(reason_code="BORED")


# ----------------------------- API ------------------------------------- #

@pytest.fixture
def api():
    from app.database import Base, get_db
    from app.main import app
    from app.models.ticket import Ticket
    from app.models.user import User
    from app.services.auth import get_current_user

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        for uid, role in [(1, "SUPER_ADMIN"), (2, "ADMIN"), (3, "MANAGER")]:
            db.add(User(id=uid, username=role.lower(), name=f"{role.title()} User",
                        role=role, password_hash="x", active=True))
        for i, biz in enumerate(["Acme Stores", "Bharat Mart", "Chennai Foods"], start=1):
            db.add(Ticket(
                reference=f"SKP-TEST-{i}", business_name=biz, contact_name="C",
                phone="9000000000", business_type="Retail", address_line1="A",
                city="Bengaluru", state="KA", pincode="560001",
                product_category="POS", issue_category="Other", description="d",
            ))
        db.commit()

    def _db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    who = {"id": 2}

    def _user():
        with Session() as db:
            u = db.get(User, who["id"])
            db.expunge(u)
            return u

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _user
    try:
        yield TestClient(app), who, Session, engine
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


def _delete(client, ref, body):
    return client.request("DELETE", f"/api/v1/admin/tickets/{ref}", json=body)


def test_delete_without_reason_is_422(api):
    client, _, _, _ = api
    assert _delete(client, "SKP-TEST-1", {}).status_code == 422
    assert _delete(client, "SKP-TEST-1", {"reason_code": "OTHER"}).status_code == 422
    # No body at all is rejected too (it used to be optional).
    assert client.delete("/api/v1/admin/tickets/SKP-TEST-1").status_code == 422


def test_manager_cannot_delete(api):
    client, who, _, _ = api
    who["id"] = 3
    assert _delete(client, "SKP-TEST-1", {"reason_code": "DUPLICATE"}).status_code == 403


def test_admin_deletes_and_it_is_listed(api):
    client, who, _, _ = api
    who["id"] = 2
    r = _delete(client, "SKP-TEST-1", {"reason_code": "OTHER", "reason": "Customer, \"closed\" shop"})
    assert r.status_code == 200, r.text
    assert _delete(client, "SKP-TEST-2", {"reason_code": "TEST"}).status_code == 200

    # Gone from the normal list and detail.
    refs = [t["reference"] for t in client.get("/api/v1/admin/tickets").json()["items"]]
    assert "SKP-TEST-1" not in refs and "SKP-TEST-3" in refs
    assert client.get("/api/v1/admin/tickets/SKP-TEST-1").status_code == 404
    # Deleting twice is a 404 (already hidden), not a second record.
    assert _delete(client, "SKP-TEST-1", {"reason_code": "TEST"}).status_code == 404

    rows = client.get("/api/v1/admin/tickets/deleted").json()
    assert [r["reference"] for r in rows] == ["SKP-TEST-2", "SKP-TEST-1"]  # newest first
    first = rows[1]
    assert first["business_name"] == "Acme Stores"
    assert first["deleted_by_name"] == "Admin User"
    assert first["deleted_by_role"] == "ADMIN"
    assert first["reason_code"] == "OTHER"
    assert first["reason_label"] == "Other"
    assert first["reason"] == 'Customer, "closed" shop'
    assert first["deleted_at"]

    # Filters.
    only_test = client.get("/api/v1/admin/tickets/deleted", params={"reason_code": "TEST"}).json()
    assert [r["reference"] for r in only_test] == ["SKP-TEST-2"]
    by_name = client.get("/api/v1/admin/tickets/deleted", params={"q": "acme"}).json()
    assert [r["reference"] for r in by_name] == ["SKP-TEST-1"]


def test_deleted_list_access(api):
    client, who, _, _ = api
    who["id"] = 3
    assert client.get("/api/v1/admin/tickets/deleted").status_code == 403
    who["id"] = 1
    assert client.get("/api/v1/admin/tickets/deleted").status_code == 200


def test_restore_is_super_admin_only_and_brings_ticket_back(api):
    client, who, _, _ = api
    who["id"] = 2
    assert _delete(client, "SKP-TEST-3", {"reason_code": "RAISED_IN_ERROR"}).status_code == 200

    # Admin can delete but cannot undo.
    assert client.post("/api/v1/admin/tickets/SKP-TEST-3/restore").status_code == 403

    who["id"] = 1
    r = client.post("/api/v1/admin/tickets/SKP-TEST-3/restore", json={"note": "deleted by mistake"})
    assert r.status_code == 200, r.text
    assert client.get("/api/v1/admin/tickets/SKP-TEST-3").status_code == 200
    assert client.get("/api/v1/admin/tickets/deleted").json() == []
    # Restoring a live ticket is a 404 from the deleted-only loader.
    assert client.post("/api/v1/admin/tickets/SKP-TEST-3/restore").status_code == 404

    events = [e["event_type"] for e in client.get("/api/v1/admin/tickets/SKP-TEST-3/events").json()]
    assert "DELETED" in events and "RESTORED" in events


# ----------------------------- migration -------------------------------- #

def test_migration_adds_columns_and_backfills_old_deletions():
    """A pre-existing DB without the reason columns gets them on boot, and
    tickets deleted before this change get their reason from the event log."""
    from app.services.ticket_service import ensure_ticket_delete_reason_columns

    engine = create_engine("sqlite://", poolclass=StaticPool)
    with engine.begin() as c:
        c.execute(text("CREATE TABLE tickets (id INTEGER PRIMARY KEY, deleted_at TIMESTAMP)"))
        c.execute(text(
            "CREATE TABLE ticket_events (id INTEGER PRIMARY KEY, ticket_id INTEGER, "
            "event_type VARCHAR(40), note TEXT, created_at TIMESTAMP)"
        ))
        c.execute(text(
            "INSERT INTO tickets (id, deleted_at) VALUES "
            "(1, '2026-10-01 10:00:00'), (2, '2026-10-02 10:00:00'), (3, NULL)"
        ))
        c.execute(text(
            "INSERT INTO ticket_events (ticket_id, event_type, note, created_at) VALUES "
            "(1, 'DELETED', 'old reason', '2026-10-01 10:00:00'), "
            "(2, 'DELETED', NULL, '2026-10-02 10:00:00')"
        ))

    ensure_ticket_delete_reason_columns(engine)
    ensure_ticket_delete_reason_columns(engine)  # idempotent

    cols = {c["name"] for c in inspect(engine).get_columns("tickets")}
    assert {"deleted_reason_code", "deleted_reason"} <= cols
    with engine.connect() as c:
        rows = c.execute(text(
            "SELECT id, deleted_reason_code, deleted_reason FROM tickets ORDER BY id"
        )).all()
    assert rows == [
        (1, "OTHER", "old reason"),
        (2, "OTHER", "Not recorded"),
        (3, None, None),  # live ticket untouched
    ]
