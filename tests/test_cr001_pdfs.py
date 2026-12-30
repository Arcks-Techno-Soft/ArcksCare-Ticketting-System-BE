"""CR-001 step 2: who appears on ticket and installation PDFs (FR-SIG-11)."""
from datetime import timedelta
from pathlib import Path

import pymupdf
import pytest

from .cr001_support import (  # noqa: F401
    MANAGER, NOW, REF, TOKEN, URL, env, load, make_ticket,
)
from .test_cr001_ticket_signoff import PNG

INST = "INS-TEST-1"
SIGNER = "Asha & <Rao>"  # must be printed as typed, not read as markup
OLD_FOOTER, NEW_FOOTER = "mutual acknowledgement", "customer acknowledgement"


def _text(data):
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return " ".join(" ".join(page.get_text() for page in doc).split())


def _saved(reference, prefix):
    from app.config import get_settings
    return _text((Path(get_settings().local_upload_dir) / reference / f"{prefix}-{reference}.pdf").read_bytes())


def _sign_off(text):
    """The signatures and everything after them."""
    return text[text.index("SIGNATURES"):]


def _sub_engineer(cls):
    return cls(name="Ravi Sub", phone="9000000002", location="Mysuru")


def _make_installation(Session, *, status="COMPLETED", **resolution):
    from app.models.installation import (
        Installation, InstallationResolution, InstallationSubEngineer,
    )
    with Session() as db:
        inst = Installation(
            reference=INST, business_name="Biz", business_category="Retail", contact_name="Contact",
            phone="9000000000", invoice_number="INV-1", status=status, assigned_engineer_id=1,
        )
        inst.sub_engineers.append(_sub_engineer(InstallationSubEngineer))
        db.add(inst)
        db.flush()
        db.add(InstallationResolution(
            installation_id=inst.id, customer_sign_token=TOKEN,
            customer_sign_token_expires_at=NOW + timedelta(days=30), **resolution,
        ))
        db.commit()


def _installation_pdf(Session):
    from app.models.installation import Installation, InstallationResolution
    from app.services.installation_pdf import generate_installation_pdf
    with Session() as db:
        return _text(generate_installation_pdf(
            db.query(Installation).one(), db.query(InstallationResolution).one()))


def _ticket_pdf(Session):
    from app.services.pdf_generator import generate_resolution_pdf
    with Session() as db:
        t = load(db)
        return _text(generate_resolution_pdf(t, t.resolution))


def _submit_field(client, url):
    return client.post(url, data={"sub_engineer_id": 1, "customer_signer_name": SIGNER}, files={
        "customer_signature": ("c.png", PNG, "image/png"),
    })


def _assert_only_collected(part):
    """The customer's signature and the collector's name, no second box."""
    for words in (f"Customer {SIGNER}", "Attended by: Admin User", "Collected by: Ravi Sub", NEW_FOOTER):
        assert words in part, part
    assert "Engineer" not in part and "not signed" not in part, part


def _add_second_signature(resolution):
    """As a field link did on earlier builds, when the sub-engineer also signed."""
    resolution.engineer_signed_at = resolution.customer_signed_at
    resolution.engineer_signer_name = "Ravi Sub"


# ------------------------------- tickets --------------------------------- #

@pytest.mark.parametrize("url", [f"{URL}/sign-customer", f"/api/v1/sign/{TOKEN}/customer"])
def test_new_ticket_pdf(env, url):
    client, Session, _ = env
    make_ticket(Session, signed=False, pdf=False, contact_name="Contact")
    r = client.post(url, data={"signer_name": SIGNER}, files={"signature": ("s.png", PNG, "image/png")})
    assert r.status_code < 300, r.text
    part = _sign_off(_saved(REF, "resolution"))
    assert f"Customer {SIGNER}" in part
    assert "Attended by: Admin User" in part
    assert NEW_FOOTER in part and OLD_FOOTER not in part
    for absent in ("not signed", "Engineer", "Collected by", "Contact"):
        assert absent not in part


def test_field_link_ticket_pdf_names_the_collector(env):
    from app.models.sub_engineer import SubEngineer
    client, Session, _ = env
    make_ticket(Session, signed=False, pdf=False, contact_name="Contact")
    with Session() as db:
        t = load(db)
        t.sub_engineers.append(_sub_engineer(SubEngineer))
        t.resolution.field_sign_link_generated_at = NOW
        db.commit()
    r = _submit_field(client, f"/api/v1/sign/{TOKEN}/field")
    assert r.status_code == 201, r.text
    _assert_only_collected(_sign_off(_saved(REF, "resolution")))

    # Removing the sub-engineer later is still allowed and loses nothing.
    client.user_id = MANAGER
    assert client.delete(f"{URL}/sub-engineers/1").status_code == 204
    assert client.post(f"{URL}/pdf/regenerate").status_code == 200
    _assert_only_collected(_sign_off(_saved(REF, "resolution")))


def test_second_signature_on_an_earlier_cr001_ticket_is_kept(env):
    """D3: signed after the CR-001 mark was added, while the sub-engineer still signed."""
    client, Session, _ = env
    make_ticket(Session, signed=False, pdf=False)
    r = client.post(f"{URL}/sign-customer", data={"signer_name": SIGNER},
                    files={"signature": ("s.png", PNG, "image/png")})
    assert r.status_code == 200, r.text
    with Session() as db:
        _add_second_signature(load(db).resolution)
        db.commit()
    client.user_id = MANAGER
    assert client.post(f"{URL}/pdf/regenerate").status_code == 200
    part = _sign_off(_saved(REF, "resolution"))
    for words in (f"Customer {SIGNER}", "Sub-Engineer Ravi Sub", "Collected by: Ravi Sub"):
        assert words in part, part


def _make_old(Session, **resolution):
    """Signed on a build before CR-001: its event has no CR-001 mark."""
    from app.models.ticket import TicketEvent
    make_ticket(Session, contact_name="Contact")
    with Session() as db:
        t = load(db)
        t.resolution.customer_signer_name = "Someone Else"
        for key, value in resolution.items():
            setattr(t.resolution, key, value)
        t.events.append(TicketEvent(event_type="CUSTOMER_SIGNED", payload={"signer_name": "Someone Else"}))
        db.commit()


@pytest.mark.parametrize("signer, box", [(None, "Engineer Admin User"), ("Ravi Sub", "Sub-Engineer Ravi Sub")])
def test_old_ticket_pdf_is_unchanged_when_regenerated(env, signer, box):
    client, Session, _ = env
    _make_old(Session, engineer_signed_at=NOW, engineer_signer_name=signer)
    client.user_id = MANAGER
    assert client.post(f"{URL}/pdf/regenerate").status_code == 200
    part = _sign_off(_saved(REF, "resolution"))
    assert "Customer Contact" in part and box in part and OLD_FOOTER in part
    for absent in ("Someone Else", "Attended by", "Collected by", NEW_FOOTER):
        assert absent not in part


def test_old_ticket_never_signed_by_the_engineer(env):
    """Like T9: old name and footer, but no empty engineer box."""
    _, Session, _ = env
    _make_old(Session)
    part = _sign_off(_ticket_pdf(Session))
    assert "Customer Contact" in part and OLD_FOOTER in part
    assert "Attended by: Admin User" in part and "Engineer" not in part


def test_third_party_pdf_without_a_signature(env):
    _, Session, _ = env
    make_ticket(Session, signed=False, service_type="THIRD_PARTY_SUPPORT")
    text = _ticket_pdf(Session)
    assert "SIGNATURES" not in text and "Attended by: Admin User" in text


# ----------------------------- installations ------------------------------ #

def test_new_installation_pdf(env):
    client, Session, _ = env
    _make_installation(Session)
    r = client.post(f"/api/v1/admin/installations/{INST}/sign-customer",
                    data={"signer_name": SIGNER}, files={"signature": ("s.png", PNG, "image/png")})
    assert r.status_code == 200, r.text
    part = _sign_off(_saved(INST, "installation"))
    assert f"Customer {SIGNER}" in part and "Attended by: Admin User" in part and NEW_FOOTER in part
    for absent in ("not signed", "Engineer", "Collected by", "Contact"):
        assert absent not in part


def test_field_link_installation_pdf_names_the_collector(env):
    client, Session, _ = env
    _make_installation(Session, field_sign_link_generated_at=NOW)
    r = _submit_field(client, f"/api/v1/sign/installations/{TOKEN}/field")
    assert r.status_code == 201, r.text
    _assert_only_collected(_sign_off(_saved(INST, "installation")))

    # D3: a second signature from an earlier CR-001 build is kept.
    from app.models.installation import InstallationResolution
    with Session() as db:
        _add_second_signature(db.query(InstallationResolution).one())
        db.commit()
    part = _sign_off(_installation_pdf(Session))
    assert "Sub-Engineer Ravi Sub" in part and "Collected by: Ravi Sub" in part


def test_old_installation_pdf_is_unchanged(env):
    _, Session, _ = env
    _make_installation(Session, customer_signed_at=NOW, engineer_signed_at=NOW,
                       customer_signer_name="Someone Else")
    part = _sign_off(_installation_pdf(Session))
    assert "Customer Contact" in part and "Engineer Admin User" in part and OLD_FOOTER in part
    assert "Someone Else" not in part and "Attended by" not in part
