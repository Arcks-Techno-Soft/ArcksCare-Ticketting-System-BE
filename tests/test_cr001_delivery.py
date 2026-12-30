"""CR-001 step 4: marking the last shipment delivered closes a signed-off ticket
when nothing else blocks it (FR-SIG-06), with one alert (FR-SIG-19)."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from .cr001_support import (  # noqa: F401
    MANAGER, NOW, OTHER_ENGINEER, URL, env, load, make_ticket,
)
from .test_cr001_ticket_signoff import _events, _sign, _unsigned


def _deliver(client, shipment_id=1):
    return client.post(f"{URL}/shipments/{shipment_id}/deliver")


def _status(Session):
    with Session() as db:
        return load(db).status


def test_sign_then_deliver_closes_and_alerts_once(env):
    """TC-W05."""
    client, Session, alerts = env
    _unsigned(Session, in_transit=1)
    assert _sign(client).json()["status"] == "RESOLVED"
    assert alerts == []
    client.user_id = MANAGER
    r = _deliver(client)
    assert r.status_code == 200, r.text
    assert r.json()["id"] == 1 and r.json()["delivered_at"]  # same reply as before
    assert _status(Session) == "CLOSED"
    assert _events(Session)[-2:] == [("PARTS_DELIVERED", MANAGER), ("CLOSED", MANAGER)]
    assert len(alerts) == 1


def test_only_the_last_delivery_closes(env):
    client, Session, alerts = env
    make_ticket(Session, in_transit=2)
    assert _deliver(client, 1).status_code == 200
    assert (_status(Session), alerts) == ("RESOLVED", [])
    assert _deliver(client, 2).status_code == 200
    assert _status(Session) == "CLOSED" and len(alerts) == 1


@pytest.mark.parametrize("fields", [
    dict(signed=False, pdf=False),
    dict(fee=500),
    dict(fee=500, paid=True),  # paid, but not verified by an Admin
    dict(service_type="THIRD_PARTY_SUPPORT", signed=False, pdf=False),
    dict(status="RESOLVING"),
])
def test_delivery_does_not_close_a_ticket_blocked_by_something_else(env, fields):
    client, Session, alerts = env
    make_ticket(Session, in_transit=1, **fields)
    assert _deliver(client).status_code == 200
    assert _status(Session) == fields.get("status", "RESOLVED")
    assert [kind for kind, _ in _events(Session)] == ["PARTS_DELIVERED"]
    assert alerts == []


def test_payment_verified_first_then_delivery_closes(env):
    client, Session, alerts = env
    make_ticket(Session, in_transit=1, fee=500, paid=True)
    assert client.post(f"{URL}/verify-payment", json={}).json()["status"] == "RESOLVED"
    assert alerts == []
    _deliver(client)
    assert _status(Session) == "CLOSED" and len(alerts) == 1


def test_a_double_click_on_the_last_shipment_is_harmless(env):
    client, Session, alerts = env
    make_ticket(Session, in_transit=1)
    first, second = _deliver(client), _deliver(client)
    assert (first.status_code, second.status_code) == (200, 200)
    assert second.json()["delivered_at"] == first.json()["delivered_at"]
    assert [kind for kind, _ in _events(Session)] == ["PARTS_DELIVERED", "CLOSED"]
    assert len(alerts) == 1


def test_an_undelivered_shipment_on_a_closed_ticket_is_still_refused(env):
    client, Session, alerts = env
    make_ticket(Session, in_transit=1, status="CLOSED")
    assert _deliver(client).status_code == 409
    assert _deliver(client, 99).status_code == 409
    assert alerts == []


def test_who_may_deliver_is_unchanged(env):
    client, Session, _ = env
    make_ticket(Session, in_transit=1, raised_by_id=OTHER_ENGINEER)  # can see it
    client.user_id = OTHER_ENGINEER
    assert _deliver(client).status_code == 403
    assert _status(Session) == "RESOLVED"


def test_last_two_shipments_delivered_at_the_same_moment(env):
    client, Session, alerts = env
    make_ticket(Session, in_transit=2)
    with ThreadPoolExecutor(2) as pool:
        codes = [r.status_code for r in pool.map(lambda i: _deliver(client, i), (1, 2))]
    assert codes == [200, 200]
    assert _status(Session) == "CLOSED"
    assert [kind for kind, _ in _events(Session)].count("CLOSED") == 1
    assert len(alerts) == 1
