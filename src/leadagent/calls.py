"""The call lifecycle. CallService.start is the only code that may place a phone call.

A call row moves DIALING -> IN_PROGRESS -> PROCESSING -> a final status. Leaving DIALING or IN_PROGRESS
always goes through _settle, a conditional update, so a call that several events try to end (hang-up,
Twilio status, sweep, voicemail) is finished once. Limit: one server process.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select

from leadagent import audit, costs, db, optout
from leadagent.agent.session import CallSession
from leadagent.audit import AuditKind
from leadagent.compliance import Check, ComplianceResult, evaluate_lead, normalize_phone
from leadagent.config import Settings
from leadagent.db import IN_FLIGHT, CallOutcome, CallStatus, Clock, utcnow
from leadagent.events import EventBus
from leadagent.integrations import Integrations
from leadagent.postcall import UNANSWERED, process_call

# Holds the conversation and returns the recording path. The default runs the scripted dry run for
# simulated calls and the voice pipeline otherwise; the eval harness passes its own.
Converse = Callable[[CallSession, Any], Awaitable[Path | None]]  # (session, transport)

MODES = ("browser", "phone", "simulated")
RETRYABLE = (CallStatus.COMPLETED, CallStatus.FAILED, CallStatus.NO_ANSWER)
CONNECT_TIMEOUT = timedelta(seconds=120)
TRANSFER_TIMEOUT = timedelta(seconds=120)
SID_WAIT_S = 2.0  # Twilio can open the media stream before place_call has returned the SID
SWEEP_EVERY_S = 5.0
# Twilio statuses that end a call nobody answered.
TWILIO_UNANSWERED = {
    "busy": CallOutcome.BUSY,
    "no-answer": CallOutcome.NO_ANSWER,
    "failed": CallOutcome.FAILED,
    "canceled": CallOutcome.NO_ANSWER,
}


class RetryRefused(Exception):
    """The call is not in a state that can be retried. The API maps this to 409."""


@dataclass(frozen=True)
class StartResult:
    call_id: str
    status: Literal["blocked", "failed", "dialing"]
    reason: str = ""
    checks: list[dict[str, Any]] = field(default_factory=list)  # ComplianceResult.as_dicts()
    code: Literal["", "not_configured", "provider_error", "shutting_down"] = ""  # why a `failed` start failed


async def default_converse(session: CallSession, transport: Any) -> Path | None:
    if transport is None:  # dry run: scripted conversation, real tools + delivery
        from leadagent.simulate import run_dry_run

        await run_dry_run(session)
        return None
    from leadagent.agent.bot import run_call

    return await run_call(transport, session, telephony=session.mode == "phone")


def voicemail_message(settings: Settings) -> str:
    """The fixed voicemail text. It says nothing about the lead: others may hear it."""
    return (
        f"Hello, this is an automated message from {settings.seller}, using an artificial voice. "
        f"You can call us back at {settings.callback_number}. "
        f"To stop these calls, call toll free {settings.tollfree_optout_number}. Goodbye."
    )


def _transfer_status(facts: dict[str, Any]) -> str:
    return (facts.get("transfer") or {}).get("status", "")


def _suppressed(phone: str) -> bool:
    return (normalize_phone(phone) or phone) in db.dnc_phones()


def _lead_spoke(transcript: list[dict[str, Any]]) -> bool:
    return any(t["role"] == "lead" for t in transcript)


def _sha256(path: str) -> str:
    if not path or not Path(path).exists():
        return ""
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class CallService:
    def __init__(
        self,
        settings: Settings,
        integrations: Integrations,
        bus: EventBus,
        clock: Clock = utcnow,
        converse: Converse | None = None,
    ) -> None:
        self.settings, self.integrations, self.bus, self.clock = settings, integrations, bus, clock
        self.converse = converse
        self.sessions: dict[str, CallSession] = {}  # pending + live calls, by call id
        self._tasks: set[asyncio.Task] = set()
        self._released: set[str] = set()  # phone legs already hung up, or left to play a voicemail message
        self._closing = False

    # ------------------------------------------------------------------ start

    async def start(self, lead_id: int, mode: str, *, campaign_item_id: int | None = None) -> StartResult:
        """Gate, claim and dial. Raises KeyError for an unknown lead."""
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}")
        lead = db.get_lead(lead_id)
        if lead is None:
            raise KeyError(lead_id)
        lookup, crm_status = await self._crm_lookup(lead)
        if self._closing:
            return StartResult("", "failed", "the server is shutting down", code="shutting_down")

        call, result = self._claim(lead, mode, crm_status, "error" not in lookup, campaign_item_id)
        checks = result.as_dicts()
        await self.bus.publish(call.id, "crm_lookup", lookup)
        await self.bus.publish(call.id, "compliance_check", {"allowed": result.allowed, "checks": checks})
        if not result.allowed:
            await self.bus.publish(call.id, "call_blocked", {"reason": result.reason})
            return StartResult(call.id, "blocked", result.reason, checks)

        if mode != "simulated" and self.converse is None and not self.settings.voice_ready:
            reason = "voice keys missing: set AWS_BEARER_TOKEN_BEDROCK (or ANTHROPIC_API_KEY), DEEPGRAM_API_KEY and CARTESIA_API_KEY"
            return await self._start_failed(call.id, reason, checks, "not_configured")
        telephony = self.integrations.telephony
        if mode == "phone" and telephony.mode == "mock":
            reason = "phone calls need TWILIO_* settings; use 'Talk in browser' instead"
            return await self._start_failed(call.id, reason, checks, "not_configured")

        session = CallSession(call_id=call.id, lead=lead, settings=self.settings, integrations=self.integrations,
                              bus=self.bus, mode=mode, clock=self.clock, stream_token=secrets.token_urlsafe(32))
        self.sessions[call.id] = session
        if mode == "simulated":
            self.spawn(self.run(session, None))
        elif mode == "phone":
            # Its own task: if the caller is cancelled, the phone may ring anyway and we still need its SID.
            return await asyncio.shield(self.spawn(self._dial(call, session, checks)))
        return StartResult(call.id, "dialing", checks=checks)

    async def _dial(self, call: db.Call, session: CallSession, checks: list[dict[str, Any]]) -> StartResult:
        self._record_dial(call)
        try:
            sid = await self.integrations.telephony.place_call(call.phone, call.id, session.stream_token)
        except Exception as e:  # the attempt still counts: the request may have reached the provider
            logger.warning(f"[{call.id}] place_call failed: {e}")
            return await self._start_failed(call.id, str(e), checks, "provider_error")
        session.twilio_sid = sid
        db.update_call(call.id, twilio_sid=sid)
        await session.emit("dialing", to=call.phone, twilio_sid=sid)
        if call.id not in self.sessions:  # ended while place_call was still waiting for its answer
            await self._hang_up(call.id, sid)
        elif self._closing:
            await self._cancel_ringing(call.id, "the server is shutting down")
        return StartResult(call.id, "dialing", checks=checks)

    async def _crm_lookup(self, lead: db.Lead) -> tuple[dict[str, Any], str | None]:
        """The crm_lookup event data (with `error` if the CRM could not answer) and the status the gate uses."""
        crm = self.integrations.crm
        try:
            rec = await crm.lookup(lead.email, lead.phone)
        except Exception as e:
            logger.warning(f"CRM lookup failed: {e}")
            return {"found": False, "error": str(e), "mode": crm.mode}, None
        if rec is None:
            return {"found": False, "status": "new lead", "mode": crm.mode}, None
        # Email and phone can match different contacts. Any blocking status wins.
        blocked = {s.upper() for s in self.settings.crm_block_statuses}
        blocking = [s for s in (rec.status, *rec.other_statuses) if s.upper() in blocked]
        status = blocking[0] if blocking else rec.status
        return {"found": True, "status": status, "mode": crm.mode}, status

    def _claim(
        self, lead: db.Lead, mode: str, crm_status: str | None, crm_known: bool, campaign_item_id: int | None
    ) -> tuple[db.Call, ComplianceResult]:
        """Decide and insert the call row in one write transaction, so nothing can change in between."""
        now = self.clock()

        def insert(s: db.Session, result: ComplianceResult) -> db.Call:
            ok = result.allowed
            call = db.Call(
                lead_id=lead.id, phone=lead.phone, mode=mode, created_at=now, campaign_item_id=campaign_item_id,
                compliance=result.as_dicts(), status=CallStatus.DIALING if ok else CallStatus.BLOCKED,
                outcome="" if ok else CallOutcome.BLOCKED.value, block_reason="" if ok else result.reason,
            )
            s.add(call)
            s.flush()  # the in-flight index is checked here
            data = {"allowed": ok, "mode": mode, "reason": result.reason,
                    "policy_version": result.policy_version, "checks": result.as_dicts()}
            audit.append(AuditKind.GATE_DECISION, phone=lead.phone, call_id=call.id, data=data, now=now, session=s)
            return call

        try:
            with db.write_session() as s:
                result = evaluate_lead(lead, self.settings, now=now, mode=mode, crm_status=crm_status,
                                       crm_known=crm_known)
                return insert(s, result), result
        except IntegrityError:
            logger.info(f"{lead.phone} is already on a call")
        # The index is the second guard, for when the gate's own in_flight check did not block.
        checks = [c for c in result.checks if c.name != "in_flight"]
        checks.append(Check("in_flight", False, "call already in progress", rule_source="database index"))
        result = ComplianceResult(allowed=False, checks=checks, policy_version=result.policy_version)
        with db.write_session() as s:
            return insert(s, result), result

    def _record_dial(self, call: db.Call) -> None:
        """Before place_call, so the attempt counts even if the provider's reply is lost."""
        now = self.clock()
        with db.write_session() as s:
            s.get_one(db.Call, call.id).dialed_at = now
            audit.append(AuditKind.DIAL_ATTEMPTED, phone=call.phone, call_id=call.id,
                         data={"mode": call.mode, "dialed_at": now.isoformat()}, now=now, session=s)

    async def _start_failed(
        self, call_id: str, reason: str, checks: list[dict[str, Any]], code: Literal["not_configured", "provider_error"]
    ) -> StartResult:
        self._settle(call_id, CallStatus.FAILED, CallOutcome.FAILED, "", block_reason=reason)
        self.sessions.pop(call_id, None)
        await self.bus.publish(call_id, "call_failed", {"reason": reason})
        return StartResult(call_id, "failed", reason, checks, code)

    # ------------------------------------------------------------- connection

    async def attach_phone(self, call_id: str, stream_token: str, call_sid: str) -> CallSession | None:
        """The session a Twilio media stream belongs to, or None if the stream may not join it."""
        session = self.sessions.get(call_id)
        if session is None or session.mode != "phone" or session.attached or not session.stream_token:
            return None
        if not hmac.compare_digest(session.stream_token.encode(), stream_token.encode()):
            return None
        session.stream_token = ""  # single use; cleared before the first await
        waited = 0.0
        while not session.twilio_sid and waited < SID_WAIT_S:
            await asyncio.sleep(0.05)
            waited += 0.05
        if not session.twilio_sid or session.twilio_sid != call_sid:
            logger.warning(f"[{call_id}] media stream has the wrong call SID")
            return None
        session.attached = True
        return session

    async def run(self, session: CallSession, transport: Any) -> None:
        """Run a connected call through `converse`, then finish(). start() spawns it for simulated calls.

        If the task is cancelled the process is going away: the row stays in flight for recover().
        """
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            session.attached = True
            with db.write_session() as s:
                call = s.get_one(db.Call, session.call_id)
                if call.status != CallStatus.DIALING:
                    logger.warning(f"[{session.call_id}] connected after the call had ended")
                    return
                opted_out = _suppressed(call.phone)
                if not opted_out:
                    call.status, call.started_at = CallStatus.IN_PROGRESS, self.clock()
            if opted_out:
                await self._cancel_ringing(session.call_id, "the number was put on the do-not-call list")
                return
            recording = None
            try:
                recording = await (self.converse or default_converse)(session, transport)
            except Exception:
                logger.exception(f"[{session.call_id}] conversation crashed")
                await session.emit("pipeline_error")
            await self.finish(session, recording)
        finally:
            self._tasks.discard(task)

    # -------------------------------------------------------------------- end

    def _settle(
        self,
        call_id: str,
        status: CallStatus,
        outcome: str,
        disposition: str,
        *,
        was: tuple[CallStatus, ...] = IN_FLIGHT,
        **fields: Any,
    ) -> db.Call | None:
        """End a call that is still in one of the `was` statuses; None if something else already has.

        An outcome already on the row (voicemail) is kept. A blank outcome means the result is not known yet.
        """
        now = self.clock()
        with db.write_session() as s:
            call = s.get(db.Call, call_id)
            if call is None or call.status not in was:
                return None
            for key, value in fields.items():
                setattr(call, key, value)
            call.status, call.disposition = status, disposition
            call.outcome = call.outcome or str(outcome)
            call.ended_at = call.ended_at or now
            if call.outcome:
                final = CallStatus.NO_ANSWER if call.outcome in UNANSWERED else CallStatus.COMPLETED
                data = {
                    "status": (CallStatus.FAILED if status == CallStatus.FAILED else final).value,
                    "outcome": call.outcome,
                    "disposition": disposition,
                    "recording_sha256": _sha256(call.recording_path),
                    "transcript_sha256": audit.content_hash(call.transcript),
                }
                audit.append(AuditKind.CALL_FINISHED, phone=call.phone, call_id=call_id, data=data, now=now, session=s)
            return call

    async def finish(self, session: CallSession, recording: Path | None) -> None:
        """Apply the opt-out backstop, store the result, hang up and process the call once.

        While a transfer is still ringing the result is unknown, so delivery waits for transfer_resolved().
        A lead who has opted out is hung up instead, so that no closer can pick up.
        """
        await session.settle()  # a booking may still be in flight when the lead hangs up
        call_id, transcript = session.call_id, session.transcript
        call = db.get_call(call_id)
        if call is None or call.status not in IN_FLIGHT:
            return
        opted_out = self._backstop(call_id, session.lead.phone, transcript, session.disposition) or session.opted_out
        session.opted_out = opted_out  # a transfer request still under way reads it when it returns
        voicemail = call.outcome == CallOutcome.VOICEMAIL
        answered = opted_out or (_lead_spoke(transcript) and not voicemail)
        if (opted_out or voicemail) and _transfer_status(session.facts) == "dialing":
            session.facts["transfer"] = {**session.facts["transfer"], "status": "failed"}  # nobody to transfer
        transfer = _transfer_status(session.facts)
        waiting = transfer == "dialing"
        if opted_out:
            disposition = "dnc_request"
        elif waiting:
            disposition = ""
        elif answered:
            disposition = session.disposition or "incomplete"
        else:
            disposition = "no_conversation"
        outcome = "" if waiting else CallOutcome.ANSWERED if answered else CallOutcome.NO_CONVERSATION
        settled = self._settle(
            call_id, CallStatus.PROCESSING, outcome, disposition,
            transcript=list(transcript), facts=dict(session.facts),
            recording_path=str(recording) if recording and recording.exists() else "",
        )
        self.sessions.pop(call_id, None)
        if settled is None:
            return
        await session.emit("call_ended", disposition=disposition or "waiting for the transfer", turns=len(transcript))
        if session.mode == "phone" and transfer not in ("dialing", "connected") and call_id not in self._released:
            await self._hang_up(call_id, session.twilio_sid)
        self._released.discard(call_id)
        if not waiting:
            await self._deliver(call_id)
        elif requested := session.running.get("transfer_to_human"):
            self.spawn(self._late_transfer(call_id, session.twilio_sid, requested[1]))

    async def _late_transfer(self, call_id: str, sid: str, request: asyncio.Task[dict[str, Any]]) -> None:
        """The transfer request outlasted the conversation. If it fails, no callback will ever report a result."""
        await asyncio.wait({request})
        if request.cancelled() or request.exception() or not request.result().get("ok"):
            await self._hang_up(call_id, sid)
            await self.transfer_resolved(call_id, "failed")

    def _backstop(self, call_id: str, phone: str, transcript: list[dict[str, Any]], disposition: str) -> bool:
        """Scan the finished call for an opt-out. An error here must not lose the rest of the call."""
        try:
            return optout.apply_backstop(call_id, phone, transcript, disposition, now=self.clock())
        except Exception:
            logger.exception(f"[{call_id}] opt-out backstop failed")
            return disposition == "dnc_request" or phone in db.dnc_phones()

    async def _never_connected(self, call_id: str, outcome: CallOutcome, reason: str, *, hang_up: bool) -> bool:
        """End a call whose audio never started. False if it had connected or ended already."""
        call = self._settle(call_id, CallStatus.PROCESSING, outcome, "no_conversation", was=(CallStatus.DIALING,),
                            block_reason=reason)
        if call is None:
            return False
        self.sessions.pop(call_id, None)
        await self.bus.publish(call_id, "call_ended", {"disposition": call.disposition, "turns": 0, "reason": reason})
        if hang_up and call_id not in self._released:
            await self._hang_up(call_id, call.twilio_sid)
        self._released.discard(call_id)
        self.spawn(self._deliver(call_id))
        return True

    async def _cancel_ringing(self, call_id: str, reason: str) -> bool:
        return await self._never_connected(call_id, CallOutcome.NO_ANSWER, reason, hang_up=True)

    async def stop_ringing(self, phone: str) -> None:
        """The number was suppressed outside a call: cancel phone calls to it that have not connected yet."""
        for call_id, session in list(self.sessions.items()):
            if session.mode == "phone" and (normalize_phone(session.lead.phone) or session.lead.phone) == phone:
                await self._cancel_ringing(call_id, "the number was put on the do-not-call list")

    async def _hang_up(self, call_id: str, sid: str) -> bool:
        if not sid:
            return False
        try:
            await self.integrations.telephony.hangup(sid)
            return True
        except Exception as e:
            logger.warning(f"[{call_id}] hang-up failed: {e}")
            return False

    async def hangup(self, call_id: str) -> None:
        """The operator's hang-up button. Raises KeyError if there is no call to end."""
        session = self.sessions.get(call_id)
        if await self._abort_transfer(call_id):
            if session is not None and session.end_call is not None:
                await session.end_call(reason="dashboard")
        elif session is not None and session.end_call is not None:
            await session.end_call(reason="dashboard")
        elif not await self._cancel_ringing(call_id, "cancelled before it connected"):
            raise KeyError(call_id)

    async def _abort_transfer(self, call_id: str) -> bool:
        """End the lead's leg while the closer's phone is ringing, which finish() would leave alone."""
        session, call = self.sessions.get(call_id), db.get_call(call_id)
        if call is None or call.outcome or _transfer_status(session.facts if session else call.facts) != "dialing":
            return False
        if await self._hang_up(call_id, call.twilio_sid) and session:
            self._released.add(call_id)
        await self.transfer_resolved(call_id, "no_answer")
        return True

    # ------------------------------------------------------- provider results

    async def twilio_status(self, call_id: str, status: str, duration: str = "") -> None:
        """A verified Twilio call-status callback."""
        call = db.get_call(call_id)
        if call is None:
            return
        if call.leg_ended_at is None and (status == "completed" or status in TWILIO_UNANSWERED):
            db.update_call(call_id, leg_ended_at=self.clock())
        await self.bus.publish(call_id, "twilio_status", {"status": status, "duration": duration})
        if status == "completed" and duration.isdigit() and self.integrations.telephony.mode != "mock":
            # place_call always asks for machine detection. Twilio may repeat this callback.
            used = {"twilio": {"call_seconds": int(duration), "machine_detections": 1}}
            if cost := costs.add(call_id, used, once="twilio"):
                await self.bus.publish(call_id, "cost", costs.event(cost))
        if status in TWILIO_UNANSWERED:
            await self._never_connected(call_id, TWILIO_UNANSWERED[status], f"twilio: {status}", hang_up=False)
        elif status == "completed":  # both are no-ops for a call that ran normally
            reason = "the call ended before its audio connected"
            if not await self._never_connected(call_id, CallOutcome.NO_CONVERSATION, reason, hang_up=False):
                await self.transfer_resolved(call_id, "no_answer")  # the lead hung up while the closer's phone rang

    async def mark_voicemail(self, call_id: str) -> None:
        """A machine answered: leave the policy's message or hang up, outcome voicemail."""
        session, call = self.sessions.get(call_id), db.get_call(call_id)
        if session is None or call is None or call.status not in IN_FLIGHT or call.outcome:
            return
        db.update_call(call_id, outcome=CallOutcome.VOICEMAIL.value)
        policy, left = self.settings.voicemail_policy, False
        if policy == "message":
            left = await self._leave_message(session)
        # Now, not in finish(): the pipeline may still have speech queued.
        if left or await self._hang_up(call_id, session.twilio_sid):
            self._released.add(call_id)
        audit.append(AuditKind.VOICEMAIL_DETECTED, phone=call.phone, call_id=call_id,
                     data={"policy": policy, "message_left": left}, now=self.clock())
        await session.emit("voicemail_detected", policy=policy, message_left=left)
        if session.end_call is not None:
            await session.end_call(reason="voicemail")
        else:
            await self._never_connected(call_id, CallOutcome.VOICEMAIL, "voicemail", hang_up=True)
        if call_id not in self.sessions:  # finished while we were waiting on the provider
            self._released.discard(call_id)

    async def _leave_message(self, session: CallSession) -> bool:
        if not self.settings.leaves_voicemail:
            logger.warning(f"[{session.call_id}] no voicemail left: SELLER_NAME, CALLBACK_NUMBER and "
                           "TOLLFREE_OPTOUT_NUMBER must all be set")
            return False
        try:
            await self.integrations.telephony.leave_message(session.twilio_sid, voicemail_message(self.settings))
            return True
        except Exception as e:
            logger.warning(f"[{session.call_id}] could not leave a voicemail: {e}")
            return False

    async def transfer_resolved(self, call_id: str, status: Literal["connected", "no_answer", "failed"]) -> None:
        """Record the result of a ringing transfer; the first result wins. The live session may be gone already.

        A closer cannot take a call whose lead has opted out: it counts as failed and the lead is hung up.
        Post-call delivery then starts in the background, because Twilio is waiting for our reply.
        """
        session, call = self.sessions.get(call_id), db.get_call(call_id)
        if call is None:
            return
        facts = session.facts if session else dict(call.facts)
        if _transfer_status(facts) != "dialing" or (session is None and call.outcome):
            return
        opted_out = call.disposition == "dnc_request" or bool(session and session.opted_out) or _suppressed(call.phone)
        refused = opted_out and status == "connected"
        if refused:
            status = "failed"
        facts["transfer"] = {**facts["transfer"], "status": status}
        disposition = "dnc_request" if opted_out else "transferred" if status == "connected" else "callback"
        audit.append(AuditKind.TRANSFER_RESULT, phone=call.phone, call_id=call_id, data={"status": status},
                     now=self.clock())
        if session:
            if session.disposition != "dnc_request":
                session.disposition = disposition
            db.update_call(call_id, facts=dict(facts))
        else:
            self._settle(call_id, CallStatus.PROCESSING, CallOutcome.ANSWERED, disposition,
                         was=(CallStatus.PROCESSING,), facts=facts)
        if refused and await self._hang_up(call_id, call.twilio_sid) and call_id in self.sessions:
            self._released.add(call_id)
        await self.bus.publish(call_id, "transfer_result", {"status": status})
        if session is None:
            self.spawn(self._deliver(call_id))

    # --------------------------------------------------------------- delivery

    async def _deliver(self, call_id: str, *, manual: bool = False) -> dict[str, Any]:
        return await process_call(call_id, self.settings, self.integrations, self.bus, clock=self.clock, manual=manual)

    async def retry(self, call_id: str) -> dict[str, Any]:
        """Re-run failed post-call steps and return the delivery status per step.

        Raises KeyError for an unknown call and RetryRefused unless its delivery has finished.
        """
        with db.write_session() as s:
            call = s.get(db.Call, call_id)
            if call is None:
                raise KeyError(call_id)
            if call.status not in RETRYABLE or not call.delivery:
                raise RetryRefused(f"nothing to retry while the call is {call.status.value.replace('_', ' ')}")
            call.status = CallStatus.PROCESSING  # a second retry is refused from here on
        return await self._deliver(call_id, manual=True)

    # --------------------------------------------------- recovery and cleanup

    async def recover(self, *, wait: bool = True) -> int:
        """Startup: finish what the last process left behind; returns the number of calls.

        Rows are settled before this returns. wait=False leaves hang-ups and delivery to the background.
        """
        db.interrupt_in_flight()
        with db.session_scope() as s:
            rows = s.exec(select(db.Call).where(db.Call.status == CallStatus.PROCESSING)).all()
        jobs = []
        for call in rows:
            interrupted = call.ended_at is None
            if interrupted:
                self._settle_interrupted(call)
            elif not call.outcome and _transfer_status(call.facts) == "dialing":
                continue  # the closer may still answer; Twilio's callback or the sweep resolves it
            elif not call.outcome:
                self._settle_without_outcome(call)
            jobs.append(self.spawn(self._resume(call, hang_up=interrupted)))
        if wait and jobs:
            await asyncio.wait(jobs)
        return len(jobs)

    def _settle_interrupted(self, call: db.Call) -> None:
        """Rebuild the result from what was persisted while the call was live."""
        with db.session_scope() as s:
            query = select(db.Event).where(db.Event.call_id == call.id, db.Event.kind == "transcript")
            events = s.exec(query.order_by(col(db.Event.id))).all()
        transcript = [
            {"role": e.data["role"], "text": e.data["text"], "t": e.data.get("t", 0), "ts": e.ts.isoformat(),
             **({"interrupted": True} if e.data.get("interrupted") else {})}
            for e in events
        ] or call.transcript
        facts, disposition = dict(call.facts), call.disposition
        voicemail = call.outcome == CallOutcome.VOICEMAIL
        if _transfer_status(facts) == "dialing":  # nobody can tell any more, so a person should follow up
            facts["transfer"] = {**facts["transfer"], "status": "failed"}
            disposition = disposition or "callback"
        if voicemail:
            disposition = "no_conversation"
        if self._backstop(call.id, call.phone, transcript, disposition):
            disposition = "dnc_request"
        wav = self.settings.recordings_dir / f"{call.id}.wav"
        self._settle(
            call.id, CallStatus.PROCESSING, CallOutcome.INTERRUPTED,
            disposition or ("incomplete" if _lead_spoke(transcript) else "no_conversation"),
            was=(CallStatus.PROCESSING,), transcript=transcript, facts=facts,
            recording_path=str(wav) if wav.exists() else call.recording_path,
        )

    def _settle_without_outcome(self, call: db.Call) -> bool:
        """Finish a call that waited for a transfer result but no longer has a ringing transfer."""
        transfer, spoke = _transfer_status(call.facts), _lead_spoke(call.transcript)
        after = {"connected": "transferred", "no_answer": "callback", "failed": "callback"}
        disposition = call.disposition or after.get(transfer) or ("incomplete" if spoke else "no_conversation")
        outcome = CallOutcome.ANSWERED if transfer or spoke else CallOutcome.NO_CONVERSATION
        settled = self._settle(call.id, CallStatus.PROCESSING, outcome, disposition, was=(CallStatus.PROCESSING,))
        return settled is not None

    async def _resume(self, call: db.Call, *, hang_up: bool) -> None:
        """`call` is the row as the last process left it."""
        if call.outcome == CallOutcome.VOICEMAIL:
            in_use = self._left_message(call.id)  # still playing
        else:
            opted_out = db.get_call(call.id).disposition == "dnc_request"
            in_use = _transfer_status(call.facts) in ("dialing", "connected") and not opted_out
        if hang_up and not in_use:
            await self._hang_up(call.id, call.twilio_sid)
        await self._deliver(call.id)

    @staticmethod
    def _left_message(call_id: str) -> bool:
        with db.session_scope() as s:
            query = select(db.Event).where(db.Event.call_id == call_id, db.Event.kind == "voicemail_detected")
            return any(e.data.get("message_left") for e in s.exec(query))

    async def sweep(self, now: datetime) -> None:
        """Expire calls that never connected and transfers with no result."""
        with db.session_scope() as s:
            rows = s.exec(select(db.Call).where(col(db.Call.status).in_((*IN_FLIGHT, CallStatus.PROCESSING)))).all()
            started = [c.id for c in rows if c.status == CallStatus.IN_PROGRESS]
            connected = set(s.exec(select(db.Event.call_id).where(
                col(db.Event.call_id).in_(started), db.Event.kind == "call_connected")))
        for call in rows:
            if call.status == CallStatus.DIALING:
                if now - (call.dialed_at or call.created_at) >= CONNECT_TIMEOUT:
                    reason = f"not connected after {CONNECT_TIMEOUT.seconds} s"
                    await self._never_connected(call.id, CallOutcome.NO_ANSWER, reason, hang_up=True)
            elif call.status == CallStatus.IN_PROGRESS:  # e.g. a browser that answered but never sent audio
                session = self.sessions.get(call.id)
                late = call.started_at and now - call.started_at >= CONNECT_TIMEOUT
                if late and call.id not in connected and session and session.end_call:
                    await session.end_call(reason="never connected")
            elif not call.outcome and call.ended_at and now - call.ended_at >= TRANSFER_TIMEOUT:
                if _transfer_status(call.facts) == "dialing":
                    await self.transfer_resolved(call.id, "no_answer")
                elif self._settle_without_outcome(call):
                    self.spawn(self._deliver(call.id))

    async def sweep_forever(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_EVERY_S)
            try:
                await self.sweep(self.clock())
            except Exception:
                logger.exception("sweep failed")

    # ------------------------------------------------------------------ tasks

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Run in the background. close() waits for it, and an error is logged."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()):
            logger.opt(exception=error).error("background call work failed")

    async def idle(self) -> None:
        """Wait until no call or delivery is running."""
        while tasks := self._tasks - {asyncio.current_task()}:
            await asyncio.wait(tasks)

    async def close(self, timeout_s: float = 10) -> None:
        """Shutdown: refuse new calls, end live and ringing ones and wait for dials and post-call work.

        Whatever is still running after the timeout is cancelled; the next start recovers it.
        """
        self._closing = True
        for session in list(self.sessions.values()):
            if session.end_call is not None:
                try:
                    await session.end_call(reason="shutdown")
                except Exception as e:
                    logger.warning(f"[{session.call_id}] could not end the call: {e}")
            elif session.mode == "phone" and session.twilio_sid:  # without a SID, _dial() ends it
                await self._cancel_ringing(session.call_id, "the server is shutting down")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while self._tasks and (left := deadline - loop.time()) > 0:  # a finished dial or call starts its delivery
            await asyncio.wait(set(self._tasks), timeout=left)
        late = set(self._tasks)
        for task in late:
            task.cancel()
        if late:
            await asyncio.wait(late, timeout=1)
