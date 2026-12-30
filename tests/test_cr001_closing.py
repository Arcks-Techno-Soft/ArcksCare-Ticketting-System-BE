"""CR-001 closing rules: what "signed off" means without an engineer signature
(FR-SIG-12), when a ticket may close (FR-SIG-06), and that it closes and alerts
the sales rep only once (FR-SIG-19, NFR-08)."""
import pytest

from .cr001_support import URL, env, load as _load, make_ticket as _ticket  # noqa: F401


def _state(Session):
    """(status, number of closing events)"""
    with Session() as db:
        t = _load(db)
        return t.status, sum(e.event_type in ("CLOSED", "FORCE_CLOSED") for e in t.events)


def _pending(client):
    r = client.get(f"{URL}/close-preview")
    assert r.status_code == 200, r.text
    return r.json()["pending"]


# ------------------------------ FR-SIG-12 ------------------------------- #

@pytest.mark.parametrize("fields, expected", [
    (dict(), True),
    (dict(signed=False), False),
    (dict(pdf=False), False),
    (dict(resolution=False), False),
    (dict(service_type="THIRD_PARTY_SUPPORT", signed=False), True),
    (dict(service_type="THIRD_PARTY_SUPPORT", signed=False, pdf=False), False),
    (dict(service_type="REMOTE_SUPPORT", resolution=False), True),
])
def test_signoff_complete_ignores_the_engineer(env, fields, expected):
    from app.services.ticket_workflow import signoff_complete
    _, Session, _ = env
    _ticket(Session, **fields)
    with Session() as db:
        assert signoff_complete(_load(db)) is expected


def test_checklist_for_an_unsigned_site_visit(env):
    client, Session, _ = env
    _ticket(Session, signed=False, pdf=False)
    assert _pending(client) == [
        "Customer signature not collected", "Resolution PDF not generated",
    ]


def test_checklist_for_an_unconfirmed_third_party_ticket(env):
    client, Session, _ = env
    _ticket(Session, signed=False, pdf=False, service_type="THIRD_PARTY_SUPPORT",
            third_party_device_name="Device", third_party_issue_info="Issue")
    assert _pending(client) == ["Sign-off not confirmed"]


@pytest.mark.parametrize("service_type", ["SITE_VISIT", "THIRD_PARTY_SUPPORT"])
@pytest.mark.parametrize("resolution", [True, False])
def test_checklist_never_mentions_the_engineer_signature(env, service_type, resolution):
    """FR-SIG-12, FR-SIG-15."""
    client, Session, _ = env
    _ticket(Session, signed=False, pdf=False, resolution=resolution, service_type=service_type)
    pending = _pending(client)
    assert pending
    assert not any("engineer signature" in p.lower() for p in pending)


def test_app_code_does_not_mention_the_engineer_signature():
    """FR-SIG-15: only the 410 reply of the retired endpoints may say it."""
    import re
    from pathlib import Path

    from app.services.signing import ENGINEER_SIGNATURE_RETIRED

    old_wording = re.compile(r"countersign|engineer(?:['’]s)?\s+signature|both\s+signatures", re.I)
    for path in (Path(__file__).parent.parent / "app").rglob("*.py"):
        code = path.read_text(encoding="utf-8").replace(ENGINEER_SIGNATURE_RETIRED, "")
        assert not old_wording.search(code), path


def test_force_close_closes_and_alerts_once(env):
    client, Session, alerts = env
    _ticket(Session, signed=False, pdf=False)
    assert client.post(f"{URL}/force-close", json={"reason": "Customer left"}).status_code == 200
    assert client.post(f"{URL}/force-close", json={"reason": "Again"}).status_code == 409
    with Session() as db:
        event = next(e for e in _load(db).events if e.event_type == "FORCE_CLOSED")
        assert (event.from_status, event.to_status) == ("RESOLVED", "CLOSED")
        assert event.note == "Customer left"
    assert _state(Session) == ("CLOSED", 1)
    assert len(alerts) == 1


# ------------------------------ FR-SIG-06 ------------------------------- #

@pytest.mark.parametrize("fields, closes", [
    (dict(), True),
    (dict(signed=False), False),
    (dict(in_transit=1), False),
    (dict(fee=500), False),
    (dict(fee=500, paid=True), False),  # paid, but not verified by an Admin
    (dict(status="RESOLVING"), False),
    (dict(status="CLOSED"), False),
])
def test_close_if_ready(env, fields, closes):
    from app.services.ticket_workflow import close_if_ready
    _, Session, _ = env
    _ticket(Session, **fields)
    with Session() as db:
        assert close_if_ready(db, _load(db), None) is closes
        db.commit()
    assert _state(Session) == (
        "CLOSED" if closes else fields.get("status", "RESOLVED"), int(closes)
    )


def test_verifying_payment_closes_a_customer_signed_ticket(env):
    client, Session, alerts = env
    _ticket(Session, fee=500, paid=True)
    r = client.post(f"{URL}/verify-payment", json={})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "CLOSED"
    assert _state(Session) == ("CLOSED", 1)
    assert len(alerts) == 1


def test_verifying_payment_waits_for_parts_in_transit(env):
    client, Session, alerts = env
    _ticket(Session, fee=500, paid=True, in_transit=1)
    r = client.post(f"{URL}/verify-payment", json={})
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["payment_status"]) == ("RESOLVED", "VERIFIED")
    assert alerts == []


@pytest.mark.parametrize("in_transit, status", [(0, "CLOSED"), (1, "RESOLVED")])
def test_waiving_the_charge(env, in_transit, status):
    client, Session, alerts = env
    _ticket(Session, fee=500, in_transit=in_transit)
    r = client.patch(f"{URL}/service-fee", json={"service_fee_inr": 0})
    assert r.status_code == 200, r.text
    assert _state(Session)[0] == status
    assert len(alerts) == (status == "CLOSED")


# ------------------------- FR-SIG-19 / NFR-08 --------------------------- #

def test_verifying_again_after_a_charge_edit_does_not_alert_twice(env):
    client, Session, alerts = env
    _ticket(Session, fee=500, paid=True)
    assert client.post(f"{URL}/verify-payment", json={}).json()["status"] == "CLOSED"
    # Lowering the fee on the closed ticket sends the payment back to be verified.
    assert client.patch(f"{URL}/service-fee", json={"service_fee_inr": 400}).status_code == 200
    r = client.post(f"{URL}/verify-payment", json={})
    assert r.status_code == 200, r.text
    assert r.json()["payment_status"] == "VERIFIED"
    assert _state(Session) == ("CLOSED", 1)
    assert len(alerts) == 1


def test_a_second_request_with_old_data_does_not_close_again(env):
    from app.services.ticket_workflow import close_if_ready
    _, Session, _ = env
    _ticket(Session)
    with Session() as first, Session() as second:
        a, b = _load(first), _load(second)  # both see RESOLVED
        assert close_if_ready(first, a, None) is True
        first.commit()
        assert close_if_ready(second, b, None) is False
        second.commit()
    assert _state(Session) == ("CLOSED", 1)


def test_closing_fails_if_the_status_changed_after_it_was_read(env):
    """The SQLite case, where the row lock does nothing."""
    from app.services.ticket_workflow import _mark_closed
    _, Session, _ = env
    _ticket(Session)
    with Session() as first, Session() as second:
        a, b = _load(first), _load(second)
        assert _mark_closed(first, a) is True
        first.commit()
        assert _mark_closed(second, b) is False
