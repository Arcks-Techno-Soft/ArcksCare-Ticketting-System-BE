"""CR-001 step 8: the engineer-signature endpoints are retired (FR-SIG-10), and
the PDF endpoints need only the customer's signature (FR-SIG-13)."""
import pytest

from .cr001_support import (  # noqa: F401
    ADMIN, MANAGER, NOW, OTHER_ENGINEER, REF, URL, env, load, make_ticket,
)
from .test_cr001_confirm_signoff import _confirm, _third_party
from .test_cr001_installation_signoff import _load as _load_inst
from .test_cr001_pdfs import INST, _make_installation, _make_old, _saved
from .test_cr001_ticket_signoff import PNG, _events, _files, _sign, _unsigned

INST_URL = f"/api/v1/admin/installations/{INST}"
RETIRED = "Engineer signature is no longer required — update the app."
FILES = {"signature": ("s.png", PNG, "image/png")}


# ------------------------------ FR-SIG-10 ------------------------------- #

@pytest.mark.parametrize("base", [URL, INST_URL])
@pytest.mark.parametrize("files", [FILES, None])
@pytest.mark.parametrize("user_id", [ADMIN, MANAGER, OTHER_ENGINEER])
def test_sign_engineer_is_always_410(env, base, files, user_id):
    """TC-B05: any request, and neither record changes."""
    client, Session, alerts = env
    make_ticket(Session, pdf=False)
    _make_installation_beside_the_ticket(Session)
    client.user_id = user_id
    r = client.post(f"{base}/sign-engineer", files=files)
    assert (r.status_code, r.json()["detail"]) == (410, RETIRED)
    with Session() as db:
        for record, status in ((load(db), "RESOLVED"), (_load_inst(db), "COMPLETED")):
            assert record.status == status and record.events == []
            assert record.resolution.engineer_signed_at is None
            assert record.resolution.engineer_signature_storage_key is None
    assert (_files(), alerts) == ([], [])


def _make_installation_beside_the_ticket(Session):
    _make_installation(Session, customer_signed_at=NOW)


@pytest.mark.parametrize("base", [URL, INST_URL])
def test_not_logged_in_is_still_401(env, monkeypatch, base):
    from app.main import app
    from app.services.auth import get_current_user
    client, _, _ = env
    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    assert client.post(f"{base}/sign-engineer", files=FILES).status_code == 401


# ------------------------------ FR-SIG-13 ------------------------------- #

def _pdf(client, base=URL):
    return client.get(f"{base}/pdf")


def _regenerate(client):
    return client.post(f"{URL}/pdf/regenerate")


def test_ticket_pdf_before_and_after_the_customer_signs(env):
    """TC-B06."""
    client, Session, _ = env
    _unsigned(Session, fee=500)  # stays RESOLVED after signing
    client.user_id = MANAGER
    for r, code in ((_pdf(client), 404), (_regenerate(client), 409)):
        assert r.status_code == code
        assert "the customer has not signed yet" in r.json()["detail"]
        assert "engineer" not in r.json()["detail"].lower()
    assert _files() == []

    client.user_id = ADMIN
    assert _sign(client).json()["status"] == "RESOLVED"
    client.user_id = MANAGER
    assert _pdf(client).status_code == 200 and _pdf(client).json()["url"]
    r = _regenerate(client)
    assert r.status_code == 200 and r.json()["url"]
    assert "Asha Rao" in _saved(REF, "resolution")


def test_installation_pdf_before_and_after_the_customer_signs(env):
    client, Session, _ = env
    _make_installation(Session)
    r = _pdf(client, INST_URL)
    assert r.status_code == 404
    assert r.json()["detail"] == "PDF not available — the customer has not signed yet."
    assert _sign(client, f"{INST_URL}/sign-customer").status_code == 200
    assert _pdf(client, INST_URL).status_code == 200


def test_signed_on_the_old_build_but_no_pdf_yet(env):
    """Like T9 and I3: the message must not claim the customer hasn't signed."""
    client, Session, _ = env
    make_ticket(Session, pdf=False)
    _make_installation(Session, customer_signed_at=NOW)
    for base in (URL, INST_URL):
        r = _pdf(client, base)
        assert r.status_code == 404
        assert "the customer has signed" in r.json()["detail"]


def test_regenerating_an_old_record_needs_no_engineer_signature(env):
    client, Session, alerts = env
    _make_old(Session)
    client.user_id = MANAGER
    assert _regenerate(client).status_code == 200
    with Session() as db:
        assert load(db).status == "RESOLVED"  # only the PDF is made
    assert alerts == []


def test_a_charge_edit_updates_the_pdf_of_a_customer_signed_ticket(env, monkeypatch):
    from app.routers import admin
    client, Session, _ = env
    monkeypatch.setattr(
        admin, "_sync_charges_pdf", lambda db, t, _: admin._rerender_resolution_pdf(db, t))
    _unsigned(Session, fee=500)
    _sign(client)
    assert "777" not in _saved(REF, "resolution")
    assert client.patch(f"{URL}/service-fee", json={"service_fee_inr": 777}).status_code == 200
    assert "777" in _saved(REF, "resolution")


def test_third_party_messages_do_not_blame_the_customer(env):
    client, Session, _ = env
    _third_party(Session)
    assert _pdf(client).json()["detail"] == "PDF not available — sign-off has not been confirmed yet."
    _confirm(client)
    assert _pdf(client).status_code == 200
    r = _regenerate(client)  # not possible for third-party tickets, as before
    assert r.status_code == 409 and "third-party" in r.json()["detail"]
    assert [kind for kind, _ in _events(Session)] == ["SIGNOFF_CONFIRMED", "CLOSED"]
