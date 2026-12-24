"""The call lifecycle: one start path, one claim, one finish, one delivery."""

import ast
import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from sqlmodel import select

import leadagent
from leadagent import calls as calls_module
from leadagent import db, suppression
from leadagent.agent.session import CallSession
from leadagent.agent.tools import TOOL_SPECS, run_tool
from leadagent.audit import AuditEntry
from leadagent.calls import CallService, RetryRefused
from leadagent.compliance import Check, ComplianceResult
from leadagent.events import EventBus
from leadagent.integrations import Integrations
from leadagent.integrations.base import IntegrationError

PHONE = "+16025550142"
LINES = [("agent", "Hi, this is Ava, an AI assistant."), ("lead", "Hello, I own my home.")]


class FakeCall:
    """Stands in for the voice pipeline: says LINES, then waits until the call is ended."""

    def __init__(self, lines=LINES, *, hold=False):
        self.lines, self.hold, self.sessions, self.ended = lines, hold, [], asyncio.Event()

    async def __call__(self, session, transport):
        self.sessions.append(session)

        async def end_call(reason="agent"):
            self.ended.set()

        session.end_call = end_call
        await session.emit("call_connected", mode=session.mode)
        for role, text in self.lines:
            await session.add_transcript(role, text)
        if self.hold:
            await self.ended.wait()


class Counting:
    """Counts deliveries per service, with an await in the middle so that runs can interleave."""

    def __init__(self, integrations):
        self.sent = {"crm": 0, "email": 0, "slack": 0}
        self.args = {"crm": [], "email": [], "slack": []}
        self.fail = set()
        for name, method in (("crm", "sync"), ("email", "send"), ("slack", "send")):
            adapter = getattr(integrations, name)
            setattr(adapter, method, self._wrap(name, getattr(adapter, method)))

    def _wrap(self, name, real):
        async def call(*args, **kw):
            await asyncio.sleep(0.01)
            if name in self.fail:
                raise RuntimeError(f"{name} is down")
            self.sent[name] += 1
            self.args[name].append((args, kw))
            return await real(*args, **kw)

        return call


@pytest.fixture
def integrations(settings, telephony):
    integrations = Integrations.from_settings(settings)
    integrations.telephony = telephony
    return integrations


@pytest.fixture
def sent(integrations):
    return Counting(integrations)


@pytest.fixture
def svc(settings, database, integrations, frozen_clock):
    settings.dnc_registry_policy = "optional"
    return CallService(settings, integrations, EventBus(), frozen_clock, converse=FakeCall())


@pytest.fixture
def add_lead(svc, give_consent):
    def add(phone=PHONE, **kw):
        with db.session_scope() as s:
            lead = db.Lead(**{"name": "Maria Lopez", "email": "maria@example.com", "state": "AZ",
                              "timezone": "America/Phoenix", **kw}, phone=phone)
            s.add(lead)
            s.commit()
        give_consent(lead)
        return lead

    return add


async def dial(svc, lead):
    """Start a phone call; returns its id and session."""
    result = await svc.start(lead.id, "phone")
    assert result.status == "dialing", result.reason
    return result.call_id, svc.sessions[result.call_id]


def steps(call_id):
    return {name: step["status"] for name, step in db.get_call(call_id).delivery.items()}


def audit_kinds(call_id):
    with db.session_scope() as s:
        return list(s.exec(select(AuditEntry.kind).where(AuditEntry.call_id == call_id).order_by(AuditEntry.seq)))


# --------------------------------------------------------------------- start


async def test_phone_call_from_start_to_delivery(svc, add_lead, telephony, sent, frozen_clock):
    call_id, session = await dial(svc, add_lead())
    call = db.get_call(call_id)
    assert (call.status, call.dialed_at, call.twilio_sid) == (db.CallStatus.DIALING, frozen_clock(), session.twilio_sid)
    assert audit_kinds(call_id) == ["gate_decision", "dial_attempted"]

    await svc.run(session, "transport")
    call = db.get_call(call_id)
    assert (call.status, call.outcome) == (db.CallStatus.COMPLETED, "answered")
    assert [t["text"] for t in call.transcript] == [text for _, text in LINES]
    assert sent.sent == {"crm": 1, "email": 1, "slack": 1}
    assert telephony.ops("hangup") == [{"op": "hangup", "call_sid": session.twilio_sid}]
    assert audit_kinds(call_id)[-1] == "call_finished" and svc.sessions == {}


@pytest.mark.parametrize("two_leads", [False, True], ids=["one lead", "two leads, one number"])
async def test_ten_starts_place_one_call(svc, add_lead, telephony, two_leads):
    leads = [add_lead(), add_lead(name="Same House") if two_leads else None]
    ids = [(leads[i % 2] or leads[0]).id for i in range(10)]
    results = await asyncio.gather(*(svc.start(lead_id, "phone") for lead_id in ids))
    assert sorted(r.status for r in results) == ["blocked"] * 9 + ["dialing"]
    assert all("already in progress" in r.reason for r in results if r.status == "blocked")
    assert len(telephony.ops("place_call")) == 1


async def test_index_blocks_when_the_gate_does_not(svc, add_lead, telephony, monkeypatch):
    monkeypatch.setattr(calls_module, "evaluate_lead", lambda *a, **kw: ComplianceResult(True, [Check("x", True, "")]))
    lead = add_lead()
    results = await asyncio.gather(*(svc.start(lead.id, "phone") for _ in range(10)))
    blocked = [r for r in results if r.status == "blocked"]
    assert len(blocked) == 9 and {r.reason for r in blocked} == {"call already in progress"}
    assert len(telephony.ops("place_call")) == 1
    assert db.get_call(blocked[0].call_id).outcome == "blocked"


async def test_blocked_call_is_recorded_and_never_dialed(svc, add_lead, telephony):
    lead = add_lead()
    suppression.suppress(PHONE, "asked", "test")
    result = await svc.start(lead.id, "phone")
    call = db.get_call(result.call_id)
    assert (result.status, call.status, call.outcome) == ("blocked", db.CallStatus.BLOCKED, "blocked")
    assert "do-not-call" in result.reason and audit_kinds(result.call_id) == ["gate_decision"]
    assert telephony.calls == [] and call.dialed_at is None


async def test_unknown_lead_raises(svc):
    with pytest.raises(KeyError):
        await svc.start(999, "phone")


async def test_crm_outage_blocks_phone_calls(svc, add_lead, integrations, telephony):
    async def down(email, phone):
        raise IntegrationError("hubspot", "HTTP 503")

    integrations.crm.lookup = down
    assert (await svc.start(add_lead().id, "phone")).status == "blocked"
    assert telephony.calls == []


async def test_blocking_status_on_a_second_crm_contact_counts(svc, add_lead, integrations):
    from leadagent.integrations.crm import CrmRecord

    async def lookup(email, phone):
        return CrmRecord("1", "OPEN_DEAL", other_statuses=("UNQUALIFIED",))

    integrations.crm.lookup = lookup
    result = await svc.start(add_lead().id, "phone")
    assert result.status == "blocked" and "UNQUALIFIED" in result.reason


async def test_lost_provider_reply_still_counts_as_an_attempt(svc, add_lead, telephony, frozen_clock):
    telephony.fail_with = TimeoutError("no reply")
    result = await svc.start(add_lead().id, "phone")
    call = db.get_call(result.call_id)
    assert (result.status, result.code, call.outcome) == ("failed", "provider_error", "failed")
    assert db.attempts_since(PHONE, frozen_clock() - timedelta(hours=24)) == 1
    assert svc.sessions == {} and not db.in_flight(PHONE)


async def test_dial_is_recorded_before_the_provider_is_asked(svc, add_lead, telephony):
    seen = []
    real = telephony.place_call

    async def place_call(to, call_id, stream_token):
        seen.append(db.get_call(call_id).dialed_at)
        return await real(to, call_id, stream_token)

    telephony.place_call = place_call
    await dial(svc, add_lead())
    assert seen[0] is not None


async def test_missing_voice_keys_fail_without_an_attempt(settings, svc, add_lead, integrations, telephony):
    svc.converse = None
    result = await svc.start(add_lead().id, "phone")
    assert (result.status, result.code) == ("failed", "not_configured") and "DEEPGRAM_API_KEY" in result.reason
    assert telephony.calls == [] and db.get_call(result.call_id).dialed_at is None


async def test_call_that_ended_while_dialing_is_hung_up(svc, add_lead, telephony, frozen_clock):
    real = telephony.place_call

    async def slow(to, call_id, stream_token):
        frozen_clock.advance(seconds=121)
        await svc.sweep(frozen_clock())
        return await real(to, call_id, stream_token)

    telephony.place_call = slow
    await svc.start(add_lead().id, "phone")
    await svc.idle()
    assert len(telephony.ops("hangup")) == 1


def test_only_calls_py_places_calls():
    """Every use of the name place_call outside its definitions is in calls.py."""
    package = Path(leadagent.__file__).parent
    users = set()
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            by_name = isinstance(node, ast.Constant) and node.value == "place_call"  # getattr(x, "place_call")
            if by_name or isinstance(node, ast.Attribute) and node.attr == "place_call":
                users.add(path.relative_to(package).as_posix())
    users.discard("integrations/telephony.py")  # the adapters and the logging mock
    assert users == {"calls.py"}


# -------------------------------------------------------------------- finish


async def test_opt_out_the_model_missed_is_applied_at_the_end(svc, add_lead, telephony):
    lead = add_lead()
    _, session = await dial(svc, lead)

    async def converse(session, transport):  # bypasses add_transcript's own detector
        session.transcript.append({"role": "lead", "text": "Please stop calling me", "t": 1.0})
        session.disposition = "qualified"

    svc.converse = converse
    await svc.run(session, "transport")
    assert db.get_call(session.call_id).disposition == "dnc_request"
    assert (await svc.start(lead.id, "phone")).status == "blocked"


@pytest.mark.parametrize("status", ["dialing", "connected"])
async def test_transferred_lead_is_not_hung_up(svc, add_lead, telephony, status):
    _, session = await dial(svc, add_lead())
    session.facts["transfer"] = {"status": status, "reason": "", "to": "+16025550100"}
    await svc.run(session, "transport")
    assert telephony.ops("hangup") == []


@pytest.mark.parametrize("result, disposition, crm_status", [
    ("connected", "transferred", "CONNECTED"), ("no_answer", "callback", "ATTEMPTED_TO_CONTACT")])
async def test_delivery_waits_for_the_transfer_result(svc, add_lead, sent, integrations, result, disposition, crm_status):
    call_id, session = await dial(svc, add_lead())
    session.facts["transfer"] = {"status": "dialing", "reason": "asked", "to": "+16025550100"}
    await svc.run(session, "transport")
    assert sent.sent == {"crm": 0, "email": 0, "slack": 0} and db.get_call(call_id).outcome == ""

    await svc.transfer_resolved(call_id, result)
    await svc.transfer_resolved(call_id, "failed")  # a later callback must not change the result
    await svc.idle()
    call = db.get_call(call_id)
    assert (call.facts["transfer"]["status"], call.disposition, call.outcome) == (result, disposition, "answered")
    assert sent.sent == {"crm": 1, "email": 1, "slack": 1}
    assert (await integrations.crm.lookup("", PHONE)).status == crm_status
    assert ("nobody accepted" in str(sent.args["slack"])) == (result == "no_answer")


@pytest.mark.parametrize("live", [True, False])
async def test_operator_can_abort_a_ringing_transfer(svc, add_lead, telephony, live):
    """finish() leaves the lead's leg alone while the closer's phone rings, so the button has to end it."""
    svc.converse = FakeCall(hold=True)
    call_id, session = await dial(svc, add_lead())
    session.facts["transfer"] = {"status": "dialing", "reason": "", "to": "+16025550100"}
    running = asyncio.create_task(svc.run(session, "transport"))
    await asyncio.sleep(0.05)
    if not live:  # the pipeline has already stopped
        await session.end_call()
        await running
    await svc.hangup(call_id)
    await running
    await svc.idle()
    call = db.get_call(call_id)
    assert [op["call_sid"] for op in telephony.ops("hangup")] == [call.twilio_sid]
    assert (call.status, call.disposition) == (db.CallStatus.COMPLETED, "callback")
    assert call.facts["transfer"]["status"] == "no_answer"
    with pytest.raises(KeyError):
        await svc.hangup(call_id)


async def test_transfer_result_during_the_call_reaches_the_session(svc, add_lead):
    svc.converse = FakeCall(hold=True)
    call_id, session = await dial(svc, add_lead())
    running = svc.spawn(svc.run(session, "transport"))
    await asyncio.sleep(0.02)
    session.facts["transfer"] = {"status": "dialing", "reason": "", "to": "+16025550100"}
    await svc.transfer_resolved(call_id, "no_answer")
    assert (session.disposition, session.facts["transfer"]["status"]) == ("callback", "no_answer")
    await svc.hangup(call_id)
    await running
    assert db.get_call(call_id).disposition == "callback"


async def test_crashed_conversation_is_still_delivered(svc, add_lead, sent):
    async def crash(session, transport):
        await session.add_transcript("lead", "Hello?")
        raise RuntimeError("pipeline died")

    svc.converse = crash
    call_id, session = await dial(svc, add_lead())
    await svc.run(session, "transport")
    assert db.get_call(call_id).status == db.CallStatus.COMPLETED and sent.sent["email"] == 1


async def test_booking_in_flight_at_hang_up_is_delivered(svc, add_lead, monkeypatch):
    async def slow_booking(session, args):
        await asyncio.sleep(0.05)
        session.facts["appointment"] = {"id": "b1", "spoken": "Monday at 2 PM"}
        return {"ok": True}

    monkeypatch.setitem(TOOL_SPECS["book_appointment"], "fn", slow_booking)

    async def converse(session, transport):  # the lead hangs up while the calendar is still answering
        await session.add_transcript("lead", "The second one works")
        booking = asyncio.create_task(run_tool(session, "book_appointment", {"slot_id": 1}))
        await asyncio.sleep(0.01)
        booking.cancel()

    svc.converse = converse
    call_id, session = await dial(svc, add_lead())
    await svc.run(session, "transport")
    call = db.get_call(call_id)
    assert call.facts["appointment"]["id"] == "b1" and "Monday at 2 PM" in call.summary["summary"]


async def test_finish_twice_delivers_once(svc, add_lead, telephony, sent):
    _, session = await dial(svc, add_lead())
    await asyncio.gather(svc.finish(session, None), svc.finish(session, None))
    assert sent.sent["email"] == 1 and len(telephony.ops("hangup")) == 1


# ------------------------------------------------- transfers and the lead's leg

ASKED = ("lead", "Can I talk to a person?")


async def transferred(svc, lead):
    """The lead asked for a person: the conversation is over and the closer's phone rings."""
    svc.settings.transfer_number = "+16025550100"

    async def converse(session, transport):
        await session.add_transcript(*ASKED)
        assert (await run_tool(session, "transfer_to_human", {"reason": "asked"}))["ok"]

    svc.converse = converse
    call_id, session = await dial(svc, lead)
    await svc.run(session, "transport")
    return call_id


async def test_number_stays_in_flight_until_the_transferred_leg_ends(svc, add_lead, telephony):
    lead = add_lead()
    call_id = await transferred(svc, lead)
    while_ringing = await svc.start(lead.id, "phone")
    await svc.transfer_resolved(call_id, "connected")
    await svc.idle()
    assert db.get_call(call_id).status == db.CallStatus.COMPLETED
    while_talking = await svc.start(lead.id, "phone")
    for blocked in (while_ringing, while_talking):
        assert blocked.status == "blocked" and "already in progress" in blocked.reason
    assert len(telephony.ops("place_call")) == 1
    await svc.twilio_status(call_id, "completed")
    assert (await svc.start(lead.id, "phone")).status == "dialing"


async def test_a_lost_end_of_call_report_frees_the_number_after_the_time_limit(svc, add_lead, frozen_clock):
    lead = add_lead()
    call_id = await transferred(svc, lead)
    await svc.transfer_resolved(call_id, "connected")
    frozen_clock.advance(minutes=11)
    assert (await svc.start(lead.id, "phone")).status == "blocked"
    frozen_clock.advance(minutes=1)
    assert (await svc.start(lead.id, "phone")).status == "dialing"


async def test_opt_out_during_the_transfer_request_ends_the_call(svc, add_lead, telephony):
    svc.settings.transfer_number, real = "+16025550100", telephony.transfer

    async def slow(*args):
        await asyncio.sleep(0.05)
        await real(*args)

    async def converse(session, transport):
        await session.add_transcript(*ASKED)
        asking = asyncio.create_task(run_tool(session, "transfer_to_human", {"reason": "asked"}))
        await asyncio.sleep(0.01)
        await session.add_transcript("lead", "Actually no, stop calling me")
        results.append(await asking)

    results, telephony.transfer, svc.converse = [], slow, converse
    call_id, session = await dial(svc, add_lead())
    await svc.run(session, "transport")
    assert results[0]["ok"] is False and telephony.ops("hangup")
    await svc.transfer_resolved(call_id, "connected")
    call = db.get_call(call_id)
    assert (call.disposition, call.facts["transfer"]["status"]) == ("dnc_request", "failed")


async def test_opt_out_after_the_transfer_request_ends_the_call(svc, add_lead, telephony):
    svc.settings.transfer_number = "+16025550100"

    async def converse(session, transport):
        await session.add_transcript(*ASKED)
        await run_tool(session, "transfer_to_human", {"reason": "asked"})
        session.transcript.append({"role": "lead", "text": "Stop calling me", "t": 1.0})  # only the backstop sees it

    svc.converse = converse
    call_id, session = await dial(svc, add_lead())
    await svc.run(session, "transport")
    call = db.get_call(call_id)
    assert (call.status, call.facts["transfer"]["status"]) == (db.CallStatus.COMPLETED, "failed")
    assert len(telephony.ops("hangup")) == 1


@pytest.mark.parametrize("live", [True, False])
async def test_closer_cannot_accept_a_number_that_was_suppressed(svc, add_lead, telephony, live):
    if live:
        svc.converse = FakeCall(hold=True)
        call_id, session = await dial(svc, add_lead())
        running = asyncio.create_task(svc.run(session, "transport"))
        await asyncio.sleep(0.02)
        session.facts["transfer"] = {"status": "dialing", "reason": "", "to": "+16025550100"}
    else:
        call_id = await transferred(svc, add_lead())
    suppression.suppress(PHONE, "asked by email", "dashboard")
    await svc.transfer_resolved(call_id, "connected")
    assert telephony.ops("hangup")
    if live:
        await session.end_call()
        await running
    await svc.idle()
    call = db.get_call(call_id)
    assert call.facts["transfer"]["status"] == "failed" and call.disposition != "transferred"


@pytest.mark.parametrize("ok", [False, True])
async def test_transfer_request_that_outlasts_the_call(svc, add_lead, telephony, sent, monkeypatch, ok):
    settle = CallSession.settle
    monkeypatch.setattr(CallSession, "settle", lambda self: settle(self, 0.02))  # stands for the 10 s limit
    svc.settings.transfer_number = "+16025550100"

    async def slow(*args):
        await asyncio.sleep(0.1)
        if not ok:
            raise IntegrationError("twilio", "timeout")

    async def converse(session, transport):
        await session.add_transcript(*ASKED)
        asyncio.create_task(run_tool(session, "transfer_to_human", {"reason": "asked"}))
        await asyncio.sleep(0.01)

    telephony.transfer, svc.converse = slow, converse
    call_id, session = await dial(svc, add_lead())
    await svc.run(session, "transport")
    assert db.get_call(call_id).facts["transfer"]["status"] == "dialing" and sent.sent["email"] == 0
    await svc.idle()
    call = db.get_call(call_id)
    if ok:  # the closer's phone rings; the result is still to come
        assert (call.status, call.outcome) == (db.CallStatus.PROCESSING, "")
        await svc.transfer_resolved(call_id, "connected")
        await svc.idle()
        assert db.get_call(call_id).disposition == "transferred"
    else:
        assert (call.status, call.disposition) == (db.CallStatus.COMPLETED, "callback")
        assert call.facts["transfer"]["status"] == "failed" and len(telephony.ops("hangup")) == 1
    assert sent.sent["email"] == 1


@pytest.mark.parametrize("status, disposition", [("failed", "callback"), ("connected", "transferred")])
async def test_sweep_finishes_a_call_left_without_an_outcome(svc, add_lead, sent, frozen_clock, status, disposition):
    call_id, _ = await dial(svc, add_lead())
    svc.sessions.clear()
    db.update_call(call_id, status=db.CallStatus.PROCESSING, ended_at=frozen_clock(),
                   facts={"transfer": {"status": status, "reason": "", "to": ""}})
    frozen_clock.advance(seconds=119)
    await svc.sweep(frozen_clock())
    assert db.get_call(call_id).status == db.CallStatus.PROCESSING
    frozen_clock.advance(seconds=1)
    await svc.sweep(frozen_clock())
    await svc.idle()
    call = db.get_call(call_id)
    assert (call.status, call.outcome, call.disposition) == (db.CallStatus.COMPLETED, "answered", disposition)
    assert sent.sent["email"] == 1


# ------------------------------------------------ opt-outs while the phone rings


async def test_opt_out_before_the_answer_ends_the_call_at_pick_up(svc, add_lead, telephony):
    call_id, session = await dial(svc, add_lead())
    suppression.suppress(PHONE, "asked by email", "import")
    await svc.run(session, "transport")
    await svc.idle()
    call = db.get_call(call_id)
    assert call.status == db.CallStatus.NO_ANSWER and call.transcript == [] and svc.converse.sessions == []
    assert len(telephony.ops("hangup")) == 1


async def test_stop_ringing_cancels_calls_that_have_not_connected(svc, add_lead, telephony):
    ringing, _ = await dial(svc, add_lead())
    other, _ = await dial(svc, add_lead("+16025550177"))
    await svc.stop_ringing(PHONE)
    await svc.idle()
    assert db.get_call(ringing).status == db.CallStatus.NO_ANSWER
    assert db.get_call(other).status == db.CallStatus.DIALING and len(telephony.ops("hangup")) == 1


# --------------------------------------------------------- unanswered calls


@pytest.mark.parametrize("twilio, outcome", [
    ("busy", "busy"), ("no-answer", "no_answer"), ("failed", "failed"), ("canceled", "no_answer")])
async def test_unanswered_call_skips_email_and_slack(svc, add_lead, sent, twilio, outcome):
    call_id, _ = await dial(svc, add_lead())
    await svc.twilio_status(call_id, twilio)
    await svc.idle()
    call = db.get_call(call_id)
    assert (call.status, call.outcome) == (db.CallStatus.NO_ANSWER, outcome)
    assert steps(call_id) == {"summary": "ok", "crm": "ok", "email": "skipped", "slack": "skipped"}
    assert sent.sent == {"crm": 1, "email": 0, "slack": 0} and svc.sessions == {}


async def test_completed_without_a_stream_is_finalised(svc, add_lead):
    call_id, _ = await dial(svc, add_lead())
    await svc.twilio_status(call_id, "ringing")
    assert db.get_call(call_id).status == db.CallStatus.DIALING
    await svc.twilio_status(call_id, "completed")
    await svc.idle()
    assert db.get_call(call_id).outcome == "no_conversation" and svc.sessions == {}


async def test_completed_during_the_conversation_changes_nothing(svc, add_lead):
    svc.converse = FakeCall(hold=True)
    call_id, session = await dial(svc, add_lead())
    running = svc.spawn(svc.run(session, "transport"))
    await asyncio.sleep(0.02)
    await svc.twilio_status(call_id, "completed")
    assert db.get_call(call_id).status == db.CallStatus.IN_PROGRESS
    await svc.hangup(call_id)
    await running
    assert db.get_call(call_id).outcome == "answered"


@pytest.mark.parametrize("mode", ["browser", "phone"])
async def test_sweep_expires_calls_that_never_connect(svc, add_lead, telephony, frozen_clock, mode):
    call_id = (await svc.start(add_lead().id, mode)).call_id
    frozen_clock.advance(seconds=119)
    await svc.sweep(frozen_clock())
    assert db.in_flight(PHONE)
    frozen_clock.advance(seconds=1)
    await svc.sweep(frozen_clock())
    await svc.idle()
    assert db.get_call(call_id).status == db.CallStatus.NO_ANSWER and svc.sessions == {}
    assert len(telephony.ops("hangup")) == (mode == "phone")


async def test_sweep_resolves_a_transfer_without_a_result(svc, add_lead, frozen_clock):
    call_id, session = await dial(svc, add_lead())
    session.facts["transfer"] = {"status": "dialing", "reason": "", "to": "+16025550100"}
    await svc.run(session, "transport")
    frozen_clock.advance(seconds=119)
    await svc.sweep(frozen_clock())
    assert db.get_call(call_id).status == db.CallStatus.PROCESSING
    frozen_clock.advance(seconds=1)
    await svc.sweep(frozen_clock())
    await svc.idle()
    call = db.get_call(call_id)
    assert (call.status, call.disposition) == (db.CallStatus.COMPLETED, "callback")


async def test_lead_hanging_up_during_a_transfer_resolves_it(svc, add_lead):
    call_id, session = await dial(svc, add_lead())
    session.facts["transfer"] = {"status": "dialing", "reason": "", "to": "+16025550100"}
    await svc.run(session, "transport")
    await svc.twilio_status(call_id, "completed")
    await svc.idle()
    assert db.get_call(call_id).disposition == "callback"


async def test_operator_can_cancel_a_ringing_call(svc, add_lead, telephony):
    call_id, _ = await dial(svc, add_lead())
    await svc.hangup(call_id)
    await svc.idle()
    assert not db.in_flight(PHONE) and len(telephony.ops("hangup")) == 1
    with pytest.raises(KeyError):
        await svc.hangup(call_id)


# ----------------------------------------------------------------- voicemail


async def voicemail(svc, lead):
    """A machine answers while the agent is talking."""
    svc.converse = FakeCall([("lead", "You have reached the Lopez family, leave a message.")], hold=True)
    call_id, session = await dial(svc, lead)
    running = svc.spawn(svc.run(session, "transport"))
    await asyncio.sleep(0.02)
    await svc.mark_voicemail(call_id)
    await running
    return db.get_call(call_id)


async def test_voicemail_is_hung_up_without_a_message(svc, add_lead, telephony, sent):
    call = await voicemail(svc, add_lead())
    assert (call.outcome, call.disposition) == ("voicemail", "no_conversation")
    assert len(telephony.ops("hangup")) == 1 and telephony.ops("leave_message") == []
    assert sent.sent["email"] == 0 and "voicemail_detected" in audit_kinds(call.id)


async def test_voicemail_message_needs_every_contact_detail(svc, settings, add_lead, telephony):
    settings.voicemail_policy, settings.callback_number = "message", "+16025550111"
    await voicemail(svc, add_lead())
    assert telephony.ops("leave_message") == [] and len(telephony.ops("hangup")) == 1


async def test_voicemail_message_is_not_cut_off(svc, settings, add_lead, telephony):
    settings.voicemail_policy = "message"
    settings.callback_number, settings.tollfree_optout_number = "+16025550111", "+18005550122"
    await voicemail(svc, add_lead())
    (message,) = telephony.ops("leave_message")
    for part in ("SunPeak Solar", "artificial", "+16025550111", "+18005550122"):
        assert part in message["text"]
    assert "Maria" not in message["text"] and telephony.ops("hangup") == []


async def test_voicemail_ends_a_ringing_transfer(svc, add_lead, telephony):
    """The machine-detection verdict can come after the model has already asked for a person."""
    svc.converse = FakeCall(hold=True)
    call_id, session = await dial(svc, add_lead())
    session.facts["transfer"] = {"status": "dialing", "reason": "", "to": "+16025550100"}
    running = asyncio.create_task(svc.run(session, "transport"))
    await asyncio.sleep(0.05)
    await svc.mark_voicemail(call_id)
    await running
    call = db.get_call(call_id)
    assert (call.outcome, call.facts["transfer"]["status"]) == ("voicemail", "failed")
    assert len(telephony.ops("hangup")) == 1


async def test_voicemail_before_the_stream_connects(svc, add_lead, telephony):
    call_id, _ = await dial(svc, add_lead())
    await svc.mark_voicemail(call_id)
    await svc.idle()
    assert db.get_call(call_id).outcome == "voicemail" and svc.sessions == {}
    assert len(telephony.ops("hangup")) == 1


# --------------------------------------------------------------------- retry


async def test_retry_is_refused_until_the_call_is_over(svc, add_lead, sent):
    svc.converse = FakeCall(hold=True)
    call_id, session = await dial(svc, add_lead())
    with pytest.raises(RetryRefused):
        await svc.retry(call_id)
    running = svc.spawn(svc.run(session, "transport"))
    await asyncio.sleep(0.02)
    with pytest.raises(RetryRefused):
        await svc.retry(call_id)
    await svc.hangup(call_id)
    await running
    summary = db.get_call(call_id).summary["summary"]
    assert "2 turns" in summary and sent.sent["email"] == 1


async def test_concurrent_retries_run_once(svc, add_lead, sent):
    sent.fail.add("slack")
    call_id, session = await dial(svc, add_lead())
    await svc.run(session, "transport")
    assert db.get_call(call_id).status == db.CallStatus.FAILED
    sent.fail.clear()
    results = await asyncio.gather(svc.retry(call_id), svc.retry(call_id), return_exceptions=True)
    assert sum(isinstance(r, RetryRefused) for r in results) == 1
    assert sent.sent == {"crm": 1, "email": 1, "slack": 1}
    assert db.get_call(call_id).status == db.CallStatus.COMPLETED


async def test_nothing_to_retry_on_a_blocked_or_unplaced_call(svc, add_lead, telephony):
    telephony.fail_with = IntegrationError("twilio", "bad number")
    lead = add_lead()
    failed = await svc.start(lead.id, "phone")
    suppression.suppress(PHONE, "asked", "test")
    blocked = await svc.start(lead.id, "phone")
    for call_id in (failed.call_id, blocked.call_id):
        with pytest.raises(RetryRefused):
            await svc.retry(call_id)
    with pytest.raises(KeyError):
        await svc.retry("nope")


# ------------------------------------------------------------------ shutdown


async def test_close_waits_for_delivery_and_refuses_new_calls(svc, add_lead, sent):
    lead = add_lead()
    call_id, session = await dial(svc, lead)
    svc.spawn(svc.run(session, "transport"))
    await asyncio.sleep(0)
    await svc.close()
    assert db.get_call(call_id).status == db.CallStatus.COMPLETED and sent.sent["email"] == 1
    assert (await svc.start(lead.id, "phone")).status == "failed"


async def test_close_gives_up_after_the_timeout(svc, add_lead):
    async def stuck(session, transport):
        await asyncio.Event().wait()

    svc.converse = stuck
    call_id, session = await dial(svc, add_lead())
    svc.spawn(svc.run(session, "transport"))
    await asyncio.sleep(0)
    await svc.close(timeout_s=0.05)
    assert db.get_call(call_id).status == db.CallStatus.IN_PROGRESS  # left for recover()


async def test_shutdown_while_dialing_keeps_the_sid_and_hangs_up(svc, add_lead, telephony):
    real = telephony.place_call

    async def slow(*args):
        await asyncio.sleep(0.05)
        return await real(*args)

    telephony.place_call = slow
    starting = asyncio.create_task(svc.start(add_lead().id, "phone"))
    await asyncio.sleep(0.02)
    starting.cancel()  # as when the campaign task is cancelled
    await asyncio.gather(starting, return_exceptions=True)
    await svc.close()
    (dialed,) = telephony.ops("place_call")
    call = db.get_call(dialed["call_id"])
    assert call.twilio_sid and telephony.ops("hangup") == [{"op": "hangup", "call_sid": call.twilio_sid}]
    assert call.status == db.CallStatus.NO_ANSWER


async def test_shutdown_hangs_up_a_ringing_phone(svc, add_lead, telephony):
    call_id, _ = await dial(svc, add_lead())
    await svc.close()
    assert len(telephony.ops("hangup")) == 1 and db.get_call(call_id).status == db.CallStatus.NO_ANSWER
