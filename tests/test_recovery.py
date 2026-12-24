"""What a restart does with calls the last process left behind."""

import hashlib
import time

import pytest
from fastapi.testclient import TestClient

from leadagent import db
from leadagent.calls import CallService
from leadagent.events import EventBus
from leadagent.integrations import Integrations
from leadagent.integrations.base import IntegrationError
from leadagent.server import create_app

DONE = ("completed", "failed", "no_answer")


@pytest.fixture
def integrations(settings, telephony):
    integrations = Integrations.from_settings(settings)
    integrations.telephony = telephony
    return integrations


@pytest.fixture
def svc(settings, database, integrations, frozen_clock):
    return CallService(settings, integrations, EventBus(), frozen_clock)


@pytest.fixture
def outbox(settings):
    def count():
        names = [p.name for p in settings.outbox_dir.glob("*")] if settings.outbox_dir.exists() else []
        return sum(n.startswith("email-") for n in names), sum(n.startswith("slack-") for n in names)

    return count


async def live_call(session, *lines, **fields):
    """call1 as it looks in the database in the middle of a conversation."""
    db.update_call("call1", status=db.CallStatus.IN_PROGRESS, mode="phone", twilio_sid="CA1", **fields)
    for role, text in lines:
        await session.add_transcript(role, text)


async def test_restart_finishes_an_interrupted_call_once(settings, session, integrations, frozen_clock, outbox, telephony):
    await live_call(session, ("agent", "Hi Maria"), ("lead", "Hi, I own the house"), ("agent", "Great"))
    settings.recordings_dir.mkdir(parents=True)
    (settings.recordings_dir / "call1.wav").write_bytes(b"RIFF-audio")

    for restart in range(2):  # the second one must deliver nothing more
        with TestClient(create_app(settings, clock=frozen_clock, integrations=integrations)) as client:
            client.headers["Authorization"] = "Bearer test-token-0123456789abcdef"
            for _ in range(200):
                call = client.get("/api/calls/call1").json()
                if call["status"] in DONE:
                    break
                time.sleep(0.01)
        assert (call["status"], call["outcome"]) == ("completed", "interrupted"), restart
        assert [t["text"] for t in call["transcript"]] == ["Hi Maria", "Hi, I own the house", "Great"]
        assert call["recording_url"] == "/recordings/call1.wav"
        assert outbox() == (1, 1)
        assert telephony.ops("hangup") == [{"op": "hangup", "call_sid": "CA1"}]


async def test_recovery_applies_the_opt_out_backstop(svc, session, lead):
    await live_call(session)
    # Stored by a process that died before its own detector ran.
    await session.emit("transcript", role="lead", text="Stop calling me", interrupted=False)
    assert await svc.recover() == 1
    assert db.get_call("call1").disposition == "dnc_request" and lead.phone in db.dnc_phones()


async def test_crash_in_the_slack_step_does_not_resend(svc, session, outbox):
    done = {"status": "ok", "detail": "", "ts": ""}
    db.update_call("call1", status=db.CallStatus.PROCESSING, outcome="answered", ended_at=svc.clock(),
                   transcript=[{"role": "lead", "text": "Hi", "t": 0}],
                   delivery={"crm": done, "email": done, "slack": {**done, "status": "running"}})
    for _ in range(2):
        await svc.recover()
        call = db.get_call("call1")
        assert call.status == db.CallStatus.FAILED and "delivery unknown" in call.delivery["slack"]["detail"]
        db.update_call("call1", status=db.CallStatus.PROCESSING)  # crash again before the run finished
    assert outbox() == (0, 0)
    db.update_call("call1", status=db.CallStatus.FAILED)
    assert (await svc.retry("call1"))["slack"]["status"] == "ok"  # only a person repeats it
    assert outbox() == (0, 1)


async def test_crash_in_the_email_step_reruns_it_with_the_same_key(svc, session, integrations):
    keys, bodies = [], []
    real = integrations.email.send

    async def send(**kw):
        keys.append(kw["idempotency_key"])
        bodies.append(kw["html"])
        return await real(**kw)

    integrations.email.send = send
    wav = svc.settings.data_dir / "call1.wav"
    wav.write_bytes(b"RIFF")
    db.update_call("call1", status=db.CallStatus.PROCESSING, outcome="answered", ended_at=svc.clock(),
                   transcript=[{"role": "lead", "text": "Hi", "t": 0}], recording_path=str(wav))
    await svc.recover()
    delivery = db.get_call("call1").delivery
    delivery["email"]["status"] = "running"
    db.update_call("call1", status=db.CallStatus.PROCESSING, delivery=dict(delivery))
    svc.clock.advance(minutes=5)
    await svc.recover()
    assert keys == ["call1-email"] * 2 and bodies[0] == bodies[1]  # Resend rejects a key reused with new content
    assert db.get_call("call1").delivery["email"]["status"] == "ok"


async def test_an_email_cut_off_longer_ago_than_its_key_lives_waits_for_a_person(svc, session, outbox):
    done = {"status": "ok", "detail": "", "ts": ""}
    db.update_call("call1", status=db.CallStatus.PROCESSING, outcome="answered", ended_at=svc.clock(),
                   transcript=[{"role": "lead", "text": "Hi", "t": 0}],
                   delivery={"crm": done, "email": {**done, "status": "running"}, "slack": done})
    svc.clock.advance(hours=25)  # the provider no longer recognises the key, so it would send a second email
    await svc.recover()
    email = db.get_call("call1").delivery["email"]
    assert email["in_doubt"] and "delivery unknown" in email["detail"] and outbox() == (0, 0)
    assert (await svc.retry("call1"))["email"]["status"] == "ok" and outbox() == (1, 0)


async def test_an_email_whose_reply_was_lost_is_not_repeated_after_its_key_expired(svc, session, monkeypatch):
    sent = []

    async def lost_reply(**kw):
        sent.append(kw["idempotency_key"])
        raise IntegrationError("resend", "ReadTimeout: ")

    monkeypatch.setattr(svc.integrations.email, "send", lost_reply)
    db.update_call("call1", status=db.CallStatus.PROCESSING, outcome="answered", ended_at=svc.clock(),
                   transcript=[{"role": "lead", "text": "Hi", "t": 0}])
    await svc.recover()
    await svc.retry("call1")
    assert len(sent) == 2  # the key is alive, so the provider recognises the repeat
    svc.clock.advance(hours=25)
    assert (await svc.retry("call1"))["email"]["in_doubt"] and len(sent) == 2  # the operator is told first
    await svc.retry("call1")
    assert len(sent) == 3


@pytest.mark.parametrize("first", ["lost reply", "crash"])
async def test_a_refusal_does_not_settle_an_earlier_email_in_doubt(svc, session, monkeypatch, first):
    tries = []

    async def lost_then_refused(**kw):
        tries.append(kw["idempotency_key"])
        refused = first == "crash" or len(tries) > 1
        raise IntegrationError("resend", "HTTP 429: slow down" if refused else "ReadTimeout: ")

    monkeypatch.setattr(svc.integrations.email, "send", lost_then_refused)
    delivery = {"email": {"status": "running", "detail": ""}} if first == "crash" else {}
    db.update_call("call1", status=db.CallStatus.PROCESSING, outcome="answered", ended_at=svc.clock(),
                   transcript=[{"role": "lead", "text": "Hi", "t": 0}], delivery=delivery)
    await svc.recover()
    await svc.retry("call1")
    svc.clock.advance(hours=25)
    before = len(tries)
    assert (await svc.retry("call1"))["email"]["in_doubt"] and len(tries) == before


async def test_ringing_transfer_survives_a_restart(svc, session, telephony):
    facts = {"transfer": {"status": "dialing", "reason": "", "to": "+16025550100"}}
    db.update_call("call1", status=db.CallStatus.PROCESSING, ended_at=svc.clock(), twilio_sid="CA1", facts=facts,
                   transcript=[{"role": "lead", "text": "A person please", "t": 0}])
    assert await svc.recover() == 0
    await svc.transfer_resolved("call1", "connected")
    await svc.idle()
    call = db.get_call("call1")
    assert (call.status, call.disposition) == (db.CallStatus.COMPLETED, "transferred")
    assert telephony.ops("hangup") == []


async def test_recording_hash_is_audited(svc, session, settings):
    from sqlmodel import select

    from leadagent.audit import AuditEntry

    await live_call(session, ("lead", "Hi"))
    settings.recordings_dir.mkdir(parents=True)
    (settings.recordings_dir / "call1.wav").write_bytes(b"RIFF-audio")
    await svc.recover()
    with db.session_scope() as s:
        (entry,) = s.exec(select(AuditEntry).where(AuditEntry.kind == "call_finished")).all()
    assert hashlib.sha256(b"RIFF-audio").hexdigest() in entry.data


@pytest.mark.parametrize("message_left", [True, False])
async def test_restart_keeps_a_voicemail_result(svc, session, outbox, telephony, message_left):
    await live_call(session, ("lead", "You have reached Maria, leave a message"), outcome="voicemail")
    await session.emit("voicemail_detected", policy="message", message_left=message_left)
    await svc.recover()
    call = db.get_call("call1")
    assert (call.status, call.outcome, call.disposition) == (db.CallStatus.NO_ANSWER, "voicemail", "no_conversation")
    assert outbox() == (0, 0)
    assert len(telephony.ops("hangup")) == (not message_left)  # hanging up would cut the message off
