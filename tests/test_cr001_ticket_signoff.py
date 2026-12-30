"""CR-001 step 3: the customer's signature completes sign-off on a site-visit
ticket (FR-SIG-04, 06, 07), blocked tickets, and NFR-07 / NFR-08."""
import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pymupdf
import pytest
from PIL import Image, ImageDraw

from .cr001_support import (  # noqa: F401
    ADMIN, MANAGER, NOW, OTHER_ENGINEER, REF, TOKEN, URL, env, load, make_ticket,
)

ONSITE, LINK = f"{URL}/sign-customer", f"/api/v1/sign/{TOKEN}/customer"


def _image(fmt="PNG"):
    img = Image.new("RGB", (300, 100), "white")
    ImageDraw.Draw(img).line([(i * 6, 50 + (i * 37) % 40) for i in range(50)], fill="black", width=3)
    out = io.BytesIO()
    img.save(out, fmt)
    return out.getvalue()


PNG, JPG = _image(), _image("JPEG")


def _sign(client, url=ONSITE, signature=PNG, photo=None, name="Asha Rao"):
    files = {"signature": ("s.png", signature, "image/png")}
    if photo is not None:
        files["photo"] = ("p.jpg", photo, "image/jpeg")
    return client.post(url, data={"signer_name": name}, files=files)


def _unsigned(Session, **fields):
    make_ticket(Session, signed=False, pdf=False, **fields)


def _events(Session):
    with Session() as db:
        return [(e.event_type, e.actor_user_id) for e in sorted(load(db).events, key=lambda e: e.id)]


def _files():
    from app.config import get_settings
    root = Path(get_settings().local_upload_dir)
    return sorted(p.name for p in root.rglob("*") if p.is_file())


def _assert_nothing_saved(Session, alerts, status="RESOLVED"):
    with Session() as db:
        t = load(db)
        r = t.resolution
        assert t.status == status
        assert (r.customer_signed_at, r.customer_signer_name, r.pdf_generated_at) == (None,) * 3
    assert _events(Session) == []
    assert _files() == []
    assert alerts == []


# ------------------------------ FR-SIG-04 ------------------------------- #

@pytest.mark.parametrize("url, code, actor", [(ONSITE, 200, ADMIN), (LINK, 201, None)])
def test_signature_completes_signoff(env, url, code, actor):
    client, Session, alerts = env
    _unsigned(Session)
    r = _sign(client, url)
    assert r.status_code == code, r.text
    with Session() as db:
        t = load(db)
        assert t.status == "CLOSED"
        assert t.resolution.customer_signer_name == "Asha Rao"
        assert t.resolution.customer_signed_at and t.resolution.pdf_generated_at
        # FR-SIG-16 / 17: nothing is written for an engineer.
        assert t.resolution.engineer_signed_at is None
        assert t.resolution.engineer_signature_storage_key is None
    assert _events(Session) == [("CUSTOMER_SIGNED", actor), ("CLOSED", actor)]
    assert _files() == [f"resolution-{REF}.pdf", f"signature-customer-{REF}.png"]
    assert len(alerts) == 1


def test_signing_twice_is_refused(env):
    client, Session, alerts = env
    _unsigned(Session)
    assert _sign(client).status_code == 200
    for url in (ONSITE, LINK):
        r = _sign(client, url)
        assert (r.status_code, r.json()["detail"]) == (409, "Customer signature already recorded")
    assert len(_events(Session)) == 2 and len(alerts) == 1


@pytest.mark.parametrize("user_id, code", [(MANAGER, 403), (OTHER_ENGINEER, 404)])
def test_only_the_assignee_can_capture(env, user_id, code):
    client, Session, alerts = env
    _unsigned(Session)
    client.user_id = user_id
    r = _sign(client)
    assert r.status_code == code
    if code == 403:
        assert r.json()["detail"] == "Only the assignee can capture the customer's signature"
    _assert_nothing_saved(Session, alerts)


# ------------------------------ FR-SIG-07 ------------------------------- #

def _pdf_image_count():
    from app.config import get_settings
    with pymupdf.open(Path(get_settings().local_upload_dir) / REF / f"resolution-{REF}.pdf") as doc:
        return sum(len(page.get_images()) for page in doc)


@pytest.mark.parametrize("photo, images", [(None, 1), (JPG, 2)])
def test_optional_photo_is_in_the_pdf(env, photo, images):
    client, Session, _ = env
    _unsigned(Session)
    assert _sign(client, photo=photo).status_code == 200
    assert _pdf_image_count() == images
    kinds = [kind for kind, _ in _events(Session)]
    assert kinds == ["CUSTOMER_SIGNED"] + ["CUSTOMER_PHOTO_CAPTURED"] * (images - 1) + ["CLOSED"]


@pytest.mark.parametrize("bad", [
    dict(signature=b""), dict(signature=b"x" * 500), dict(signature=JPG),
    dict(signature=PNG + b"0" * (2 * 1024 * 1024)),
    dict(photo=b"x" * 10), dict(photo=b"x" * 500),
])
def test_bad_images_are_400(env, bad):
    client, Session, alerts = env
    _unsigned(Session)
    r = _sign(client, **bad)
    assert r.status_code == 400, r.text
    _assert_nothing_saved(Session, alerts)


# ------------------------------ FR-SIG-06 ------------------------------- #

@pytest.mark.parametrize("fields, event", [
    (dict(in_transit=1), None),
    (dict(fee=500), "PAYMENT_PENDING"),
    (dict(fee=500, paid=True), "PAYMENT_AWAITING_VERIFICATION"),
])
def test_blocked_ticket_stays_resolved_but_is_signed(env, fields, event):
    client, Session, alerts = env
    _unsigned(Session, **fields)
    r = _sign(client)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "RESOLVED"
    assert r.json()["resolution"]["pdf_generated_at"]
    assert [kind for kind, _ in _events(Session)] == ["CUSTOMER_SIGNED"] + ([event] if event else [])
    assert alerts == []


def test_verifying_payment_then_closes_it(env):
    client, Session, alerts = env
    _unsigned(Session, fee=500, paid=True)
    _sign(client)
    assert client.post(f"{URL}/verify-payment", json={}).json()["status"] == "CLOSED"
    assert len(alerts) == 1


# --------------------------- blocked tickets ----------------------------- #

@pytest.mark.parametrize("fields, words", [
    (dict(status="CLOSED"), "already closed"),
    (dict(deleted_at=NOW), "cancelled"),
    (dict(deleted_at=NOW, status="CLOSED"), "cancelled"),
    (dict(service_type="THIRD_PARTY_SUPPORT"), "Third-party"),
    (dict(service_type="REMOTE_SUPPORT"), "remote-support"),
])
def test_public_link_is_blocked(env, fields, words):
    client, Session, alerts = env
    _unsigned(Session, **fields)
    r = _sign(client, LINK)
    assert r.status_code == 409, r.text
    assert words in r.json()["detail"]
    _assert_nothing_saved(Session, alerts, fields.get("status", "RESOLVED"))


def test_link_stops_working_after_a_real_force_close(env):
    client, Session, _ = env
    _unsigned(Session)
    assert client.post(f"{URL}/force-close", json={"reason": "Customer left"}).status_code == 200
    assert _sign(client, LINK).status_code == 409
    assert _sign(client, ONSITE).status_code == 409


def test_onsite_is_locked_by_a_field_link_but_the_sign_link_is_not(env):
    client, Session, _ = env
    _unsigned(Session)
    with Session() as db:
        load(db).resolution.field_sign_link_generated_at = NOW
        db.commit()
    assert _sign(client, ONSITE).status_code == 409
    assert _files() == []
    assert _sign(client, LINK).status_code == 201


# --------------------------- NFR-07 / NFR-08 ----------------------------- #

@pytest.mark.parametrize("broken", ["pdf", "storage", "commit"])
def test_failure_saves_nothing_and_can_be_retried(env, monkeypatch, broken):
    from sqlalchemy.orm import Session as OrmSession

    from app.services import signing
    from app.services.storage import LocalStorage

    client, Session, alerts = env
    _unsigned(Session)

    def fail(*_, **__):
        raise OSError("disk full")

    save = LocalStorage.save_bytes

    def fail_on_pdf(self, content, content_type, reference, filename):
        return fail() if filename.endswith(".pdf") else save(self, content, content_type, reference, filename)

    with monkeypatch.context() as m:
        if broken == "pdf":
            m.setattr(signing, "generate_resolution_pdf", fail)
        elif broken == "storage":
            m.setattr(LocalStorage, "save_bytes", fail_on_pdf)
        else:
            m.setattr(OrmSession, "commit", fail)
        r = _sign(client, photo=JPG)
    assert r.status_code == 500
    assert "try again" in r.json()["detail"]
    _assert_nothing_saved(Session, alerts)

    assert _sign(client, photo=JPG).status_code == 200
    assert len(alerts) == 1


def test_a_failure_keeps_the_tickets_other_files(env, monkeypatch):
    from app.services import signing
    from app.services.storage import get_storage

    client, Session, _ = env
    _unsigned(Session)
    get_storage().save_bytes(b"customer upload", "image/png", REF, "attachment.png")
    monkeypatch.setattr(signing, "generate_resolution_pdf", lambda *_: 1 / 0)
    assert _sign(client).status_code == 500
    assert _files() == ["attachment.png"]


def test_two_signatures_at_the_same_moment(env):
    client, Session, alerts = env
    _unsigned(Session)
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda u: _sign(client, u), (ONSITE, ONSITE)))
    assert codes == [200, 409]
    assert [kind for kind, _ in _events(Session)] == ["CUSTOMER_SIGNED", "CLOSED"]
    assert len(alerts) == 1


def test_delete_one_file_on_cloud_storage(monkeypatch):
    """Only the named file is removed, and an error never escapes."""
    import httpx

    from app.services import storage

    s3 = object.__new__(storage.S3Storage)
    calls = []

    class Client:
        def delete_object(self, **kw):
            calls.append(kw)
            raise RuntimeError("no permission")

    s3.bucket, s3._client = "b", Client()
    s3.delete("T-1/a.png")
    assert calls == [{"Bucket": "b", "Key": "T-1/a.png"}]

    supa = object.__new__(storage.SupabaseStorage)
    supa.url, supa.bucket, supa.service_key = "https://x.test", "b", "k"
    urls = []

    def delete(url, **_):
        urls.append(url)
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "delete", delete)
    supa.delete("T-1/a.png")
    assert urls == ["https://x.test/storage/v1/object/b/T-1/a.png"]
