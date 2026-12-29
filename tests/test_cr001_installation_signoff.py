"""CR-001 step 5: the customer's signature completes sign-off on an installation
and closes it (FR-SIG-05, 07), with one alert, and NFR-07 / NFR-08."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pymupdf
import pytest

from .cr001_support import MANAGER, NOW, OTHER_ENGINEER, ADMIN, env  # noqa: F401
from .test_cr001_pdfs import INST, _make_installation
from .test_cr001_ticket_signoff import JPG, PNG, _files, _sign as _post

ONSITE = f"/api/v1/admin/installations/{INST}/sign-customer"


def _sign(client, **kw):
    return _post(client, ONSITE, **kw)


def _load(db):
    from app.models.installation import Installation
    return db.query(Installation).one()


def _events(Session):
    with Session() as db:
        return [(e.event_type, e.actor_user_id) for e in sorted(_load(db).events, key=lambda e: e.id)]


def _assert_nothing_saved(Session, alerts, status="COMPLETED"):
    with Session() as db:
        inst = _load(db)
        r = inst.resolution
        assert (inst.status, inst.closed_at) == (status, None)
        assert (r.customer_signed_at, r.customer_signer_name, r.pdf_generated_at) == (None,) * 3
    assert (_events(Session), _files(), alerts) == ([], [], [])


@pytest.mark.parametrize("photo, images", [(None, 1), (JPG, 2)])
def test_signature_closes_the_installation(env, photo, images):
    """TC-W10, TC-B03."""
    from app.config import get_settings
    client, Session, alerts = env
    _make_installation(Session)
    r = _sign(client, photo=photo)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "CLOSED" and r.json()["closed_at"]
    with Session() as db:
        res = _load(db).resolution
        assert res.customer_signer_name == "Asha Rao"
        assert res.customer_signed_at and res.pdf_generated_at and res.pdf_storage_key
        # FR-SIG-16 / 17: nothing is written for an engineer.
        assert res.engineer_signed_at is None and res.engineer_signature_storage_key is None
    assert _events(Session) == [
        ("CUSTOMER_SIGNED", ADMIN), *[("CUSTOMER_PHOTO_CAPTURED", ADMIN)] * (images - 1), ("CLOSED", ADMIN),
    ]
    assert len(alerts) == 1
    with pymupdf.open(Path(get_settings().local_upload_dir) / INST / f"installation-{INST}.pdf") as doc:
        assert sum(len(page.get_images()) for page in doc) == images


def test_signing_twice_is_refused(env):
    client, Session, alerts = env
    _make_installation(Session)
    assert _sign(client).status_code == 200
    r = _sign(client)
    assert (r.status_code, r.json()["detail"]) == (409, "Customer signature already recorded")
    assert len(_events(Session)) == 2 and len(alerts) == 1


@pytest.mark.parametrize("user_id", [MANAGER, OTHER_ENGINEER])
def test_only_the_assignee_can_capture(env, user_id):
    client, Session, alerts = env
    _make_installation(Session)
    client.user_id = user_id
    assert _sign(client).status_code == 403
    _assert_nothing_saved(Session, alerts)


@pytest.mark.parametrize("fields, words", [
    (dict(field_sign_link_generated_at=NOW), "remote signing link is active"),
    (dict(status="ASSIGNED"), "must be completed"),
    (dict(status="CLOSED"), "already closed"),
])
def test_blocked_installation(env, fields, words):
    client, Session, alerts = env
    _make_installation(Session, **fields)
    r = _sign(client)
    assert r.status_code == 409 and words in r.json()["detail"]
    _assert_nothing_saved(Session, alerts, fields.get("status", "COMPLETED"))


def test_no_resolution_yet(env):
    client, Session, _ = env
    _make_installation(Session, status="ASSIGNED")
    with Session() as db:
        db.delete(_load(db).resolution)
        db.commit()
    assert _sign(client).status_code == 409


@pytest.mark.parametrize("bad", [
    dict(signature=b""), dict(signature=b"x" * 500), dict(signature=JPG),
    dict(signature=PNG + b"0" * (2 * 1024 * 1024)),
    dict(photo=b"x" * 10), dict(photo=b"x" * 500),
])
def test_bad_images_are_400(env, bad):
    client, Session, alerts = env
    _make_installation(Session)
    assert _sign(client, **bad).status_code == 400
    _assert_nothing_saved(Session, alerts)


def test_failure_saves_nothing_and_can_be_retried(env, monkeypatch):
    from app.services import installation_signing
    client, Session, alerts = env
    _make_installation(Session)
    with monkeypatch.context() as m:
        m.setattr(installation_signing, "generate_installation_pdf", lambda *_: 1 / 0)
        r = _sign(client, photo=JPG)
    assert r.status_code == 500 and "try again" in r.json()["detail"]
    _assert_nothing_saved(Session, alerts)
    assert _sign(client, photo=JPG).status_code == 200
    assert len(alerts) == 1


def test_two_signatures_at_the_same_moment(env):
    client, Session, alerts = env
    _make_installation(Session)
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda _: _sign(client), range(2)))
    assert codes == [200, 409]
    assert [kind for kind, _ in _events(Session)] == ["CUSTOMER_SIGNED", "CLOSED"]
    assert len(alerts) == 1
