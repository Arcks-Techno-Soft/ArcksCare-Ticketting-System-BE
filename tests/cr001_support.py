"""Shared setup for the CR-001 tests: the real API on a throwaway database file,
a throwaway upload folder and no outgoing messages."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

NOW = datetime.now(timezone.utc)
REF = "SKP-TEST-1"
URL = f"/api/v1/admin/tickets/{REF}"
TOKEN = "tok"

ADMIN, OTHER_ENGINEER, MANAGER = 1, 2, 3  # user ids; ADMIN is the ticket's assignee


@pytest.fixture
def env(monkeypatch, tmp_path):
    """(client, Session, alerts). `alerts` lists the record ids whose sales rep
    would have been messaged. Set `client.user_id` to act as someone else."""
    from app.config import get_settings
    from app.database import Base, get_db
    from app.main import app
    from app.models.user import User
    from app.routers import admin
    from app.services import installation_notify, storage, ticket_notify
    from app.services.auth import get_current_user

    alerts = []
    monkeypatch.setattr(ticket_notify, "notify_sales_rep_closed", alerts.append)
    monkeypatch.setattr(admin, "notify_ticket_sales_rep_closed", alerts.append)
    monkeypatch.setattr(installation_notify, "notify_sales_rep_closed", alerts.append)
    monkeypatch.setattr(admin, "_sync_charges_pdf", lambda *_: None)
    monkeypatch.setattr(get_settings(), "local_upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(storage, "_storage_instance", storage.LocalStorage())
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)  # same as the app
    with Session() as db:
        db.add(User(id=1, username="admin", name="Admin User", role="SUPER_ADMIN",
                    password_hash="x", active=True))
        db.add(User(id=2, username="en2", name="Other Engineer", role="ENGINEER",
                    password_hash="x", active=True))
        db.add(User(id=3, username="mg1", name="Manager User", role="MANAGER",
                    password_hash="x", active=True))
        db.commit()
    client = TestClient(app)
    client.user_id = ADMIN

    def _db():
        with Session() as db:
            yield db

    def _user():
        with Session() as db:
            u = db.get(User, client.user_id)
            db.expunge(u)
            return u

    monkeypatch.setitem(app.dependency_overrides, get_db, _db)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, _user)
    yield client, Session, alerts
    engine.dispose()


def make_ticket(Session, *, signed=True, pdf=True, resolution=True, in_transit=0,
            fee=0, paid=False, **fields):
    """A RESOLVED ticket. No engineer signature is ever set."""
    from app.models.resolution import Resolution
    from app.models.shipment import TicketShipment
    from app.models.ticket import Ticket

    values = dict(
        reference=REF, business_name="Biz", contact_name="C", phone="9000000000",
        business_type="Retail", address_line1="A", city="Bengaluru", state="KA",
        pincode="560001", product_category="POS", issue_category="Other",
        description="d", status="RESOLVED", service_type="SITE_VISIT",
        warranty_status="UNDER_WARRANTY", assigned_engineer_id=1,
        acknowledged_at=NOW, accepted_at=NOW, resolving_started_at=NOW, resolved_at=NOW,
        service_fee_inr=fee, payment_status="AWAITING_VERIFICATION" if paid else "PENDING",
        payment_amount_inr=fee if paid else None,
    )
    with Session() as db:
        t = Ticket(**(values | fields))
        if resolution:
            t.resolution = Resolution(
                customer_sign_token=TOKEN,
                customer_sign_token_expires_at=NOW + timedelta(days=30),
                customer_signed_at=NOW if signed else None,
                pdf_generated_at=NOW if pdf else None,
            )
        for _ in range(in_transit):
            t.shipments.append(TicketShipment(courier_name="X", departed_at=NOW))
        db.add(t)
        db.commit()


def load(db):
    from app.models.ticket import Ticket
    return db.query(Ticket).filter(Ticket.reference == REF).one()
