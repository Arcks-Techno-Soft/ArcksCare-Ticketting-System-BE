"""CR-001 step 6: the remote field links for tickets and installations. Only the
customer signs (FR-SIG-08); the rest follows FR-SIG-04 to 06, with one alert (FR-SIG-19), all-or-nothing saving (NFR-07) and one winner when
two requests arrive together (NFR-08)."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from .cr001_support import MANAGER, NOW, REF, TOKEN, URL, env, load, make_ticket  # noqa: F401
from .test_cr001_installation_signoff import _load as _load_inst
from .test_cr001_pdfs import INST, _make_installation, _sub_engineer
from .test_cr001_ticket_signoff import JPG, PNG, _files, _sign

INST_URL = f"/api/v1/admin/installations/{INST}"


def _ticket(Session, *, link=True, **fields):
    from app.models.sub_engineer import SubEngineer
    make_ticket(Session, **(dict(signed=False, pdf=False) | fields))
    with Session() as db:
        t = load(db)
        t.sub_engineers.append(_sub_engineer(SubEngineer))
        t.resolution.field_sign_link_generated_at = NOW if link else None
        db.commit()


def _installation(Session, *, link=True, **fields):
    _make_installation(Session, field_sign_link_generated_at=NOW if link else None, **fields)


TICKET = SimpleNamespace(
    make=_ticket, load=load, ref=REF, admin=URL, field=f"/api/v1/sign/{TOKEN}/field",
    pdf=f"resolution-{REF}.pdf", waiting="RESOLVED", render="app.services.signing.generate_resolution_pdf",
)
INSTALLATION = SimpleNamespace(
    make=_installation, load=_load_inst, ref=INST, admin=INST_URL,
    field=f"/api/v1/sign/installations/{TOKEN}/field", pdf=f"installation-{INST}.pdf",
    waiting="COMPLETED", render="app.services.installation_signing.generate_installation_pdf",
)
both = pytest.mark.parametrize("kind", [TICKET, INSTALLATION], ids=["ticket", "installation"])


def _submit(client, kind, *, sub=1, name="Asha Rao", customer=PNG, engineer=None, photo=None, media=()):
    """`engineer` is what an old page still sends as the sub-engineer's signature."""
    files = [("customer_signature", ("c.png", customer, "image/png"))]
    if engineer is not None:
        files.append(("engineer_signature", ("e.png", engineer, "image/png")))
    if photo is not None:
        files.append(("photo", ("p.jpg", photo, "image/jpeg")))
    files += [("media", m) for m in media]
    return client.post(kind.field, data={"sub_engineer_id": sub, "customer_signer_name": name}, files=files)


def _events(Session, kind):
    with Session() as db:
        return [e.event_type for e in sorted(kind.load(db).events, key=lambda e: e.id)]


def _assert_only_the_customer_signed(Session, kind):
    """FR-SIG-08, 16 and 17."""
    with Session() as db:
        r = kind.load(db).resolution
        assert r.customer_signed_at and r.signed_by_sub_engineer_id == 1
        assert (r.engineer_signature_storage_key, r.engineer_signed_at,
                r.engineer_signer_name) == (None,) * 3
    assert "SUB_ENGINEER_SIGNED" not in _events(Session, kind)
    assert not [f for f in _files() if "subengineer" in f]


def _status(Session, kind):
    with Session() as db:
        return kind.load(db).status


def _assert_nothing_saved(Session, alerts, kind, status=None):
    with Session() as db:
        record = kind.load(db)
        r = record.resolution
        assert record.status == (status or kind.waiting)
        assert (r.customer_signed_at, r.engineer_signed_at, r.signed_by_sub_engineer_id,
                r.engineer_signer_name, r.pdf_generated_at) == (None,) * 5
        assert r.media == []
    assert (_events(Session, kind), _files(), alerts) == ([], [], [])


WORK_PHOTO, VIDEO = ("w.jpg", JPG, "image/jpeg"), ("v.mp4", b"video", "video/mp4")


@both
def test_customer_signature_is_saved_and_the_record_closes(env, kind):
    """TC-W09, TC-W11."""
    client, Session, alerts = env
    kind.make(Session)
    assert client.get(kind.field).json()["completed"] is False
    r = _submit(client, kind, photo=JPG, media=[WORK_PHOTO, VIDEO])
    assert r.status_code == 201, r.text
    assert r.json()["completed"] is True
    with Session() as db:
        record = kind.load(db)
        res = record.resolution
        assert record.status == "CLOSED"
        assert res.customer_signer_name == "Asha Rao" and res.pdf_generated_at
        signed = next(e for e in record.events if e.event_type == "CUSTOMER_SIGNED")
        assert signed.payload["collected_by"] == "Ravi Sub"
        assert [m.kind for m in res.media] == ["photo", "video"]
    assert _events(Session, kind) == [
        "CUSTOMER_SIGNED", "CUSTOMER_PHOTO_CAPTURED", "RESOLUTION_MEDIA_UPLOADED", "CLOSED",
    ]
    _assert_only_the_customer_signed(Session, kind)
    assert _files() == sorted([
        kind.pdf, f"signature-customer-{kind.ref}.png",
        f"photo-customer-{kind.ref}.jpg", f"field-photo-{kind.ref}-1.jpg", f"field-video-{kind.ref}-2.mp4",
    ])
    assert len(alerts) == 1

    again = _submit(client, kind)
    assert (again.status_code, again.json()["detail"]) == (409, "Customer signature already recorded")
    assert len(alerts) == 1


@both
@pytest.mark.parametrize("sent", [PNG, b"", b"not an image", b"x" * 3_000_000],
                         ids=["png", "empty", "bad", "too big"])
def test_signature_from_an_old_page_is_ignored(env, kind, sent):
    client, Session, alerts = env
    kind.make(Session)
    r = _submit(client, kind, engineer=sent)
    assert r.status_code == 201, r.text
    assert _status(Session, kind) == "CLOSED" and len(alerts) == 1
    _assert_only_the_customer_signed(Session, kind)


@both
def test_sub_engineer_is_still_required(env, kind):
    client, Session, alerts = env
    kind.make(Session)
    r = client.post(kind.field, data={"customer_signer_name": "Asha Rao"},
                    files={"customer_signature": ("c.png", PNG, "image/png")})
    assert r.status_code == 422, r.text
    _assert_nothing_saved(Session, alerts, kind)


@pytest.mark.parametrize("fields, event", [
    (dict(in_transit=1), None),
    (dict(fee=500), "PAYMENT_PENDING"),
    (dict(fee=500, paid=True), "PAYMENT_AWAITING_VERIFICATION"),
])
def test_blocked_ticket_accepts_the_signature_and_stays_resolved(env, fields, event):
    """FR-SIG-06, decision D2."""
    client, Session, alerts = env
    _ticket(Session, **fields)
    r = _submit(client, TICKET)
    assert r.status_code == 201, r.text
    assert r.json()["completed"] is True
    assert _status(Session, TICKET) == "RESOLVED"
    assert _events(Session, TICKET) == ["CUSTOMER_SIGNED"] + ([event] if event else [])
    assert TICKET.pdf in _files() and alerts == []


def test_last_delivery_closes_a_field_signed_ticket(env):
    client, Session, alerts = env
    _ticket(Session, in_transit=1)
    assert _submit(client, TICKET).status_code == 201
    client.user_id = MANAGER
    with Session() as db:
        shipment = load(db).shipments[0].id
    r = client.post(f"{URL}/shipments/{shipment}/deliver")
    assert r.status_code == 200, r.text
    assert _status(Session, TICKET) == "CLOSED" and len(alerts) == 1


@pytest.mark.parametrize("kind, fields, words", [
    (TICKET, dict(status="CLOSED"), "already closed"),
    (TICKET, dict(status="RESOLVING"), "must be resolved"),
    (TICKET, dict(deleted_at=NOW), "cancelled"),
    (TICKET, dict(service_type="THIRD_PARTY_SUPPORT"), "don't need a customer signature"),
    (TICKET, dict(service_type="REMOTE_SUPPORT"), "don't apply to remote-support"),
    (TICKET, dict(link=False), "ticket is not set up for remote signing"),
    (INSTALLATION, dict(status="CLOSED"), "already closed"),
    (INSTALLATION, dict(status="ASSIGNED"), "must be completed"),
    (INSTALLATION, dict(link=False), "installation is not set up for remote signing"),
])
def test_blocked_records_are_refused(env, kind, fields, words):
    client, Session, alerts = env
    kind.make(Session, **fields)
    r = _submit(client, kind)
    assert r.status_code == 409 and words in r.json()["detail"], r.text
    _assert_nothing_saved(Session, alerts, kind, fields.get("status"))


@both
@pytest.mark.parametrize("changes, code", [
    (dict(sub=99), 400),
    (dict(customer=b"x" * 500), 400),
    (dict(photo=b"x" * 500), 400),
    (dict(media=[WORK_PHOTO, ("a.txt", b"x", "text/plain")]), 422),
    (dict(media=[WORK_PHOTO] * 13), 422),
])
def test_bad_input_saves_nothing(env, kind, changes, code):
    client, Session, alerts = env
    kind.make(Session)
    r = _submit(client, kind, **changes)
    assert r.status_code == code, r.text
    _assert_nothing_saved(Session, alerts, kind)


@both
def test_failure_part_way_saves_nothing_and_can_be_retried(env, kind, monkeypatch):
    client, Session, alerts = env
    kind.make(Session)

    def _fail(*_):
        raise RuntimeError("disk full")

    with monkeypatch.context() as m:
        m.setattr(kind.render, _fail)
        r = _submit(client, kind, photo=JPG, media=[WORK_PHOTO, VIDEO])
        assert r.status_code == 500 and "nothing was changed" in r.json()["detail"]
    _assert_nothing_saved(Session, alerts, kind)
    assert _submit(client, kind).status_code == 201


@both
def test_two_submissions_together(env, kind):
    client, Session, alerts = env
    kind.make(Session)
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda _: _submit(client, kind), range(2)))
    assert codes == [201, 409]
    assert _events(Session, kind).count("CLOSED") == 1 and len(alerts) == 1


def test_customer_can_still_use_the_normal_link(env):
    """Both links stay open. Whichever is used first closes the ticket."""
    client, Session, alerts = env
    _ticket(Session)
    assert _sign(client, f"/api/v1/sign/{TOKEN}/customer").status_code == 201
    assert _status(Session, TICKET) == "CLOSED"
    assert client.get(TICKET.field).json()["completed"] is True
    assert _submit(client, TICKET).status_code == 409
    assert _events(Session, TICKET) == ["CUSTOMER_SIGNED", "CLOSED"] and len(alerts) == 1


@pytest.mark.parametrize("kind, fields, words", [
    (TICKET, dict(service_type="THIRD_PARTY_SUPPORT"), "don't need a customer signature"),
    (TICKET, dict(signed=True), "already started"),
    (INSTALLATION, dict(customer_signed_at=NOW), "already signed off"),
])
def test_no_new_link_when_it_could_not_be_used(env, kind, fields, words):
    client, Session, _ = env
    kind.make(Session, link=False, **fields)
    r = client.post(f"{kind.admin}/field-sign-link")
    assert r.status_code == 409 and words in r.json()["detail"], r.text
    assert _events(Session, kind) == []
