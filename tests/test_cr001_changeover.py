"""CR-001 step 9: the changeover script (FR-SIG-18, TC-B08)."""
import pytest

from scripts.close_customer_signed_records import NOTE, run

from .cr001_support import MANAGER, NOW, REF, URL, env, load, make_ticket  # noqa: F401
from .test_cr001_installation_signoff import _load as _load_inst
from .test_cr001_pdfs import INST, OLD_FOOTER, _make_installation, _saved
from .test_cr001_ticket_signoff import _files

TICKET_PDF, INST_PDF = f"resolution-{REF}.pdf", f"installation-{INST}.pdf"


def _stuck_ticket(Session, **fields):
    make_ticket(Session, **(dict(pdf=False) | fields))


def _state(Session, load_record=load):
    with Session() as db:
        r = load_record(db)
        events = [(e.event_type, e.actor_user_id, e.note) for e in sorted(r.events, key=lambda e: e.id)]
        return r.status, bool(r.resolution and r.resolution.pdf_generated_at), events


def test_dry_run_lists_both_and_changes_nothing(env, capsys):
    _, Session, alerts = env
    _stuck_ticket(Session)
    _make_installation(Session, customer_signed_at=NOW)
    assert run(Session) == (2, 0)
    out = capsys.readouterr().out
    assert out.count("would be CLOSED") == 2 and "2 records" in out and "DRY RUN" in out
    assert REF in out and INST in out
    assert _state(Session) == ("RESOLVED", False, [])
    assert _state(Session, _load_inst) == ("COMPLETED", False, [])
    assert (_files(), alerts) == ([], [])


def test_apply_closes_both_without_an_alert_and_only_once(env, capsys):
    _, Session, alerts = env
    _stuck_ticket(Session)
    _make_installation(Session, customer_signed_at=NOW)
    assert run(Session, apply=True) == (2, 0)
    closed = ("CLOSED", True, [("CLOSED", None, NOTE)])
    assert _state(Session) == _state(Session, _load_inst) == closed
    with Session() as db:
        inst = _load_inst(db)
        assert inst.closed_at
        # FR-SIG-17: nothing is written for the engineer.
        assert inst.resolution.engineer_signed_at is load(db).resolution.engineer_signed_at is None
    assert _files() == sorted([TICKET_PDF, INST_PDF])
    assert OLD_FOOTER in _saved(REF, "resolution")  # signed before the release
    assert alerts == []

    capsys.readouterr()
    assert run(Session, apply=True) == (0, 0)
    assert "0 records" in capsys.readouterr().out
    assert _state(Session) == _state(Session, _load_inst) == closed


@pytest.mark.parametrize("fields, words, event", [
    (dict(fee=500), "payment not settled", "PAYMENT_PENDING"),
    (dict(fee=500, paid=True), "payment not settled", "PAYMENT_AWAITING_VERIFICATION"),
    (dict(in_transit=1), "parts in transit", "PDF_GENERATED"),
    (dict(fee=500, in_transit=1), "payment not settled and parts in transit", "PAYMENT_PENDING"),
])
def test_blocked_ticket_gets_its_pdf_and_stays_resolved(env, capsys, fields, words, event):
    _, Session, alerts = env
    _stuck_ticket(Session, **fields)
    run(Session)
    assert f"stays RESOLVED: {words}\n" in capsys.readouterr().out
    assert run(Session, apply=True) == (1, 0)
    expected = ("RESOLVED", True, [(event, None, NOTE)])
    assert _state(Session) == expected
    assert run(Session, apply=True) == (0, 0)
    assert _state(Session) == expected and alerts == []


def test_blocked_ticket_closes_by_itself_after_delivery(env):
    client, Session, alerts = env
    _stuck_ticket(Session, in_transit=1)
    run(Session, apply=True)
    client.user_id = MANAGER
    with Session() as db:
        shipment = load(db).shipments[0].id
    assert client.post(f"{URL}/shipments/{shipment}/deliver").status_code == 200
    assert _state(Session)[0] == "CLOSED" and len(alerts) == 1


@pytest.mark.parametrize("fields", [
    dict(signed=False), dict(status="CLOSED"), dict(status="RESOLVING"), dict(deleted_at=NOW),
    dict(service_type="REMOTE_SUPPORT"), dict(service_type="THIRD_PARTY_SUPPORT"), dict(resolution=False),
])
def test_other_tickets_are_left_alone(env, fields):
    _, Session, _ = env
    _stuck_ticket(Session, **fields)
    before = _state(Session)
    assert run(Session, apply=True) == (0, 0)
    assert _state(Session) == before and _files() == []


@pytest.mark.parametrize("fields", [
    dict(), dict(status="CLOSED", customer_signed_at=NOW), dict(customer_signed_at=NOW, engineer_signed_at=NOW),
])
def test_other_installations_are_left_alone(env, fields):
    _, Session, _ = env
    _make_installation(Session, **fields)
    before = _state(Session, _load_inst)
    assert run(Session, apply=True) == (0, 0)
    assert _state(Session, _load_inst) == before


def test_engineer_signed_ticket_waiting_for_payment_is_left_alone(env):
    _, Session, _ = env
    make_ticket(Session, fee=500)
    with Session() as db:
        load(db).resolution.engineer_signed_at = NOW
        db.commit()
    assert run(Session, apply=True) == (0, 0)


def test_ticket_signed_on_the_new_build_is_left_alone(env):
    """It is only waiting for payment."""
    from .test_cr001_ticket_signoff import _sign, _unsigned
    client, Session, _ = env
    _unsigned(Session, fee=500)
    assert _sign(client).status_code == 200
    before = _state(Session)
    assert run(Session, apply=True) == (0, 0)
    assert _state(Session) == before


def test_existing_pdf_is_kept(env):
    """An old ticket whose PDF was regenerated by hand is still closed."""
    client, Session, _ = env
    _stuck_ticket(Session)
    client.user_id = MANAGER
    assert client.post(f"{URL}/pdf/regenerate").status_code == 200
    with Session() as db:
        made = load(db).resolution.pdf_generated_at
    assert run(Session, apply=True) == (1, 0)
    with Session() as db:
        assert (load(db).status, load(db).resolution.pdf_generated_at) == ("CLOSED", made)


def test_one_failure_does_not_stop_the_others(env, capsys, monkeypatch):
    _, Session, _ = env
    _stuck_ticket(Session)
    _make_installation(Session, customer_signed_at=NOW)

    def _fail(*_):
        raise RuntimeError("bad text")

    with monkeypatch.context() as m:
        m.setattr("app.services.signing.generate_resolution_pdf", _fail)
        assert run(Session, apply=True) == (2, 1)
    assert "FAILED, not changed: bad text" in capsys.readouterr().out
    assert _state(Session) == ("RESOLVED", False, [])
    assert _state(Session, _load_inst)[0] == "CLOSED"
    assert run(Session, apply=True) == (1, 0)  # tried again
    assert _state(Session)[0] == "CLOSED"
