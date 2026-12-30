"""CR-001 step 7: a third-party ticket closes when the assignee confirms sign-off,
with no signature (FR-SIG-09)."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from .cr001_support import (  # noqa: F401
    ADMIN, MANAGER, NOW, OTHER_ENGINEER, REF, URL, env, load, make_ticket,
)
from .test_cr001_pdfs import _saved
from .test_cr001_ticket_signoff import _assert_nothing_saved, _events, _files

DETAILS = dict(third_party_device_name="Acme POS", third_party_issue_info="Screen fault")


def _third_party(Session, **fields):
    make_ticket(Session, **(dict(
        signed=False, pdf=False, service_type="THIRD_PARTY_SUPPORT", **DETAILS) | fields))


def _confirm(client):
    return client.post(f"{URL}/confirm-signoff")


def test_confirm_closes_the_ticket_without_a_signature(env):
    """TC-W07."""
    client, Session, alerts = env
    _third_party(Session)
    r = _confirm(client)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "CLOSED"
    assert r.json()["resolution"]["pdf_generated_at"]
    assert _events(Session) == [("SIGNOFF_CONFIRMED", ADMIN), ("CLOSED", ADMIN)]
    assert _files() == [f"resolution-{REF}.pdf"]
    assert len(alerts) == 1
    with Session() as db:
        res = load(db).resolution
        assert res.customer_signed_at is None and res.engineer_signed_at is None
    text = _saved(REF, "resolution")
    assert "SIGNATURES" not in text and "not signed" not in text
    assert "Attended by: Admin User" in text and "Acme POS" in text


@pytest.mark.parametrize("user_id, code", [(MANAGER, 403), (OTHER_ENGINEER, 404)])
def test_only_the_assignee_can_confirm(env, user_id, code):
    client, Session, alerts = env
    _third_party(Session)
    client.user_id = user_id
    assert _confirm(client).status_code == code
    _assert_nothing_saved(Session, alerts)


@pytest.mark.parametrize("fields, words", [
    (dict(service_type="SITE_VISIT"), "Only third-party"),
    (dict(service_type="REMOTE_SUPPORT"), "Only third-party"),
    (dict(status="RESOLVING"), "must be resolved"),
    (dict(status="CLOSED"), "already closed"),  # force-closed, never confirmed
    (dict(third_party_device_name=None), "device name and issue info"),
    (dict(third_party_issue_info="  "), "device name and issue info"),
])
def test_refused(env, fields, words):
    client, Session, alerts = env
    _third_party(Session, **fields)
    r = _confirm(client)
    assert r.status_code == 409 and words in r.json()["detail"], r.text
    _assert_nothing_saved(Session, alerts, fields.get("status", "RESOLVED"))


def test_refused_without_a_resolution_or_when_cancelled(env):
    client, Session, _ = env
    _third_party(Session, resolution=False, status="RESOLVING")
    assert _confirm(client).status_code == 409
    with Session() as db:
        load(db).deleted_at = NOW
        db.commit()
    assert _confirm(client).status_code == 404


@pytest.mark.parametrize("fields, event", [
    (dict(in_transit=1), None),
    (dict(fee=500), "PAYMENT_PENDING"),
    (dict(fee=500, paid=True), "PAYMENT_AWAITING_VERIFICATION"),
])
def test_blocked_ticket_is_confirmed_but_stays_resolved(env, fields, event):
    client, Session, alerts = env
    _third_party(Session, **fields)
    r = _confirm(client)
    assert (r.status_code, r.json()["status"]) == (200, "RESOLVED")
    assert [kind for kind, _ in _events(Session)] == ["SIGNOFF_CONFIRMED"] + ([event] if event else [])
    assert alerts == []
    again = _confirm(client)
    assert again.status_code == 409 and "already confirmed" in again.json()["detail"]


def test_then_the_last_delivery_or_payment_closes_it(env):
    client, Session, alerts = env
    _third_party(Session, in_transit=1, fee=500, paid=True)
    _confirm(client)
    assert client.post(f"{URL}/verify-payment", json={}).json()["status"] == "RESOLVED"
    assert client.post(f"{URL}/shipments/1/deliver").status_code == 200
    with Session() as db:
        assert load(db).status == "CLOSED"
    assert len(alerts) == 1


def test_confirming_twice_is_refused(env):
    client, Session, alerts = env
    _third_party(Session)
    assert _confirm(client).status_code == 200
    r = _confirm(client)
    assert r.status_code == 409 and "already confirmed" in r.json()["detail"]
    assert len(_events(Session)) == 2 and len(alerts) == 1


def test_failure_saves_nothing_and_can_be_retried(env, monkeypatch):
    from app.services import signing
    client, Session, alerts = env
    _third_party(Session)
    with monkeypatch.context() as m:
        m.setattr(signing, "generate_resolution_pdf", lambda *_: 1 / 0)
        r = _confirm(client)
    assert r.status_code == 500 and "try again" in r.json()["detail"]
    _assert_nothing_saved(Session, alerts)
    assert _confirm(client).json()["status"] == "CLOSED"
    assert len(alerts) == 1


def test_two_confirmations_at_the_same_moment(env):
    client, Session, alerts = env
    _third_party(Session)
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda _: _confirm(client), range(2)))
    assert codes == [200, 409]
    assert [kind for kind, _ in _events(Session)] == ["SIGNOFF_CONFIRMED", "CLOSED"]
    assert len(alerts) == 1
