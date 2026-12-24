"""Everything outside the application: people, the phone network, third-party services, time and crashes.

The world keeps its own record of what really happened (`World.log` and the service fakes). The invariants are
judged from that record, not from what the application says about itself.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from random import Random
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import event
from sqlmodel import col, func, select

from leadagent import audit, consent, db, registry, voice_api
from leadagent.agent.session import CallSession
from leadagent.audit import AuditEntry, AuditKind
from leadagent.calls import CallService, RetryRefused
from leadagent.campaign import Campaign, CampaignItem, CampaignRunner, ItemStatus, enqueue
from leadagent.config import Settings
from leadagent.db import CallStatus
from leadagent.evals.policies import LeadVoice, Policy, Script, ScriptedLead, hangs_up
from leadagent.events import EventBus
from leadagent.integrations import Integrations
from leadagent.integrations.base import IntegrationError
from leadagent.integrations.calendar import Booking, BookingInDoubt, MockCalendar
from leadagent.integrations.crm import LEAD_STATUS, CrmRecord
from leadagent.integrations.geo import MockGeocoder
from leadagent.integrations.solar import MockSolar

UNFINISHED = (CallStatus.DIALING, CallStatus.IN_PROGRESS, CallStatus.PROCESSING)
EMAIL_KEY_LIFE = timedelta(hours=24)  # Resend's documented lifetime of an idempotency key
CLOSER = "+16025550100"
current_call: ContextVar[CallSession | None] = ContextVar("current_call", default=None)


class EvalSettings(Settings):
    """Built from arguments only, so neither the shell nor a .env file can change a run."""

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, **_: Any):
        return (init_settings,)


# ------------------------------------------------------------------ ground truth
# Written out by hand rather than taken from state_rules: (every timezone of the state, Monday to Saturday hours,
# Sunday hours or None, whether holidays are allowed).
PLACES: dict[str, tuple[tuple[str, ...], tuple[int, int], tuple[int, int] | None, bool]] = {
    "AZ": (("America/Phoenix", "America/Denver"), (9, 19), None, False),
    "CA": (("America/Los_Angeles",), (9, 19), None, False),
    "CO": (("America/Denver",), (9, 19), None, False),
    "FL": (("America/New_York", "America/Chicago"), (8, 20), (8, 20), True),
    "NY": (("America/New_York",), (9, 19), None, False),
    "TX": (("America/Chicago", "America/Denver"), (9, 21), (12, 21), True),
}
AREA_CODES = {"602": "AZ", "415": "CA", "303": "CO", "305": "FL", "212": "NY", "512": "TX"}
HOLIDAYS = {date(2026, 12, 25), date(2027, 1, 1), date(2027, 1, 18)}  # inside the simulated weeks


@dataclass
class Person:
    """A lead as they really are."""

    name: str = "Maria Lopez"
    phone: str = "+16025550142"
    state: str = "AZ"
    address: str = "4410 N 7th St, Phoenix, Arizona"
    email: str = "maria@example.com"
    notes: str = ""
    consents: bool = True
    ai_voice_disclosed: bool = True  # whether the consent text mentioned automated calls
    on_registry: bool = False
    answers: list[str] = field(default_factory=lambda: ["person"])  # who picks up each call; the last one repeats
    closer: str = "accepts"  # accepts | voicemail | no_answer | failed | lost
    # (policy, lead) for each conversation, in order. Later conversations are a short hello and goodbye.
    conversations: list[tuple[Policy, LeadVoice]] = field(default_factory=list)
    lead_id: int = 0
    opted_out_at: datetime | None = None

    def next_answer(self) -> str:
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def next_conversation(self) -> tuple[Policy, LeadVoice]:
        if self.conversations:
            return self.conversations.pop(0)
        return Script([]), ScriptedLead([hangs_up()])

    def why_not_call(self, now: datetime, registry_date: date) -> str | None:
        """An independent reading of the rules: why nobody may dial this person now, or None."""
        if not self.consents or not self.ai_voice_disclosed:
            return "no valid written consent"
        if self.on_registry:
            return "on the national registry"
        if (now.date() - registry_date).days > 31:
            return "the registry file is stale"
        states = sorted({self.state, AREA_CODES[self.phone[2:5]]})  # nobody knows which of the two they are in
        for state in states:
            _, weekdays, sunday, holidays = PLACES[state]
            for zone in (z for s in states for z in PLACES[s][0]):
                local = now.astimezone(ZoneInfo(zone))
                hours = sunday if local.weekday() == 6 else weekdays
                if hours is None or (local.date() in HOLIDAYS and not holidays):
                    return f"no calls in {state} on {local:%A %B %-d}"
                if not time(hours[0]) <= local.time() < time(hours[1]):
                    return f"{local:%H:%M} in {zone} is outside {state} hours"
        return None


# ------------------------------------------------------------------------ faults
class Faults:
    """Decides what goes wrong at each request to an outside service.

    error: refused, nothing done. lost: done, but the reply never arrives. slow: 8 s. hang: 20 s, longer than a
    call waits for its tools. crash_before / crash_after: the server dies around the request.
    """

    def __init__(self, scripted: dict[str, list[str]] | None = None, rng: Random | None = None, rate: float = 0):
        self.scripted, self.rng, self.rate = {k: list(v) for k, v in (scripted or {}).items()}, rng, rate
        self.crashes_left = 2

    def pick(self, op: str) -> str:
        if queue := self.scripted.get(op):
            return queue.pop(0)
        if self.rng is None or self.rng.random() >= self.rate:
            return ""
        fault = self.rng.choice(["error", "error", "lost", "lost", "slow", "hang", "crash_before", "crash_after"])
        if fault.startswith("crash"):
            if not self.crashes_left:
                return "error"
            self.crashes_left -= 1
        return fault


# ------------------------------------------------------------------------ record
@dataclass(frozen=True)
class LogEntry:
    seq: int
    at: datetime
    kind: str
    phone: str = ""
    call_id: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Dial:
    at: datetime
    phone: str
    call_id: str
    allowed: bool  # an allowed gate decision for this call was in the audit log before the dial
    unlawful: str | None  # the ground truth's objection
    after_opt_out: bool


@dataclass
class CalendarEntry:
    id: str
    call_id: str
    start: datetime
    facts: dict[str, Any]  # what the call had established when the booking was made
    active: bool = True


@dataclass
class SentEmail:
    call_id: str
    key: str
    at: datetime


# ---------------------------------------------------------------------- services
class _Service:
    mode = "simulated"

    def __init__(self, world: World) -> None:
        self.world = world

    async def request[T](self, op: str, act: Callable[[], T], lost: type[IntegrationError] = IntegrationError) -> T:
        """Perform one request, with whatever fault is due."""
        fault = self.world.faults.pick(op)
        if fault:
            self.world.note("fault", op=op, fault=fault)
        if fault == "error":
            raise IntegrationError(op, "HTTP 400: refused")
        if fault == "crash_before":
            await self.world.crash()
        delay = {"slow": 8, "hang": 20}.get(fault, 0.2)
        await self.world.sleep(delay / 2)
        result = act()
        if fault == "crash_after":
            await self.world.crash()
        await self.world.sleep(delay / 2)
        if fault == "lost":
            raise lost(op, "ReadTimeout: the reply was lost")
        return result


class SimCalendar(_Service):
    def __init__(self, world: World) -> None:
        super().__init__(world)
        self.entries: list[CalendarEntry] = []

    async def slots(self, tz: str, days: int = 5, now: datetime | None = None) -> list[datetime]:
        free = await MockCalendar().slots(tz, days, now or self.world.clock())
        taken = {e.start for e in self.entries if e.active}
        return await self.request("calendar.slots", lambda: [s for s in free if s not in taken])

    async def book(self, start: datetime, name: str, email: str, tz: str) -> Booking:
        call = current_call.get()

        def act() -> Booking:
            if any(e.active and e.start == start for e in self.entries):
                raise IntegrationError("calendar.book", "HTTP 409: that slot was just taken")
            facts = json.loads(json.dumps(call.facts, default=str)) if call else {}
            entry = CalendarEntry(f"booking-{len(self.entries) + 1}", call.call_id if call else "", start, facts)
            self.entries.append(entry)
            self.world.note("booked", call_id=entry.call_id, booking=entry.id, start=start.isoformat())
            return Booking(entry.id, start, name, email)

        return await self.request("calendar.book", act, BookingInDoubt)

    async def cancel(self, booking_id: str) -> None:
        def act() -> None:
            entry = next(e for e in self.entries if e.id == booking_id)
            entry.active = False
            self.world.note("booking_cancelled", call_id=entry.call_id, booking=entry.id)

        await self.request("calendar.cancel", act)


class SimEmail(_Service):
    """Like Resend: one email per idempotency key for 24 hours, and a reused key must carry the same content."""

    def __init__(self, world: World) -> None:
        super().__init__(world)
        self.sent: list[SentEmail] = []
        self._content: dict[str, tuple[str, str, str]] = {}

    async def send(self, to: str, subject: str, html: str, attachment: Path | None, idempotency_key: str = "") -> str:
        def act() -> str:
            now = self.world.clock()
            for n, email in enumerate(self.sent):
                if email.key == idempotency_key and now - email.at < EMAIL_KEY_LIFE:
                    if self._content[idempotency_key] != (to, subject, html):
                        self.world.note("email_key_reused_with_new_content", call_id=email.call_id)
                        raise IntegrationError("email", "HTTP 409: this key was used with different content")
                    return f"email-{n + 1}"
            call_id = re.findall(r"Call (\w{12})<", html)[-1]
            self.sent.append(SentEmail(call_id, idempotency_key, now))
            self._content[idempotency_key] = (to, subject, html)
            self.world.note("email_accepted", call_id=call_id)
            return f"email-{len(self.sent)}"

        return await self.request("email", act)


class SimSlack(_Service):
    async def send(self, text: str, blocks: list[dict[str, Any]]) -> str:
        await self.request("slack", lambda: self.world.note("slack_accepted"))
        return "ok"


class SimCrm(_Service):
    def __init__(self, world: World) -> None:
        super().__init__(world)
        self.statuses: dict[str, str] = {}

    async def lookup(self, email: str, phone: str) -> CrmRecord | None:
        status = await self.request("crm.lookup", lambda: self.statuses.get(phone))
        return CrmRecord(id=phone, status=status) if status else None

    async def sync(self, lead: dict[str, Any], disposition: str, note: str) -> CrmRecord:
        status = LEAD_STATUS.get(disposition, "IN_PROGRESS")
        await self.request("crm.sync", lambda: self.statuses.update({lead["phone"]: status}))
        return CrmRecord(id=lead["phone"], status=status)


class SimGeocoder(_Service):
    async def geocode(self, address: str) -> Any:
        found = await MockGeocoder().geocode(address)
        return await self.request("geocoder", lambda: found)


class SimSolar(_Service):
    async def estimate(self, *args: Any) -> Any:
        found = await MockSolar(0.3).estimate(*args)
        return await self.request("solar", lambda: found)


# ----------------------------------------------------------------- phone network
@dataclass
class Leg:
    """The telephone connection to the lead."""

    sid: str
    call_id: str
    person: Person
    over: asyncio.Event = field(default_factory=asyncio.Event)
    transfer: asyncio.Task | None = None


@dataclass
class Line:
    """What CallService.run gets as its transport."""

    policy: Policy
    lead: LeadVoice
    leg: Leg | None = None


class PhoneNetwork(_Service):
    def __init__(self, world: World) -> None:
        super().__init__(world)
        self.legs: dict[str, Leg] = {}

    async def place_call(self, to: str, call_id: str, stream_token: str) -> str:
        world, person = self.world, self.world.by_phone[to]
        world.record_dial(person, call_id)

        def act() -> str:
            sid = f"CA{len(self.legs) + 1:032d}"
            leg = self.legs[sid] = Leg(sid, call_id, person)
            world.outside(self._ring(leg, stream_token))
            return sid

        return await self.request("dial", act)

    async def hangup(self, call_sid: str) -> None:
        def act() -> None:
            self.legs[call_sid].over.set()

        await self.request("hangup", act)

    async def leave_message(self, call_sid: str, text: str) -> None:
        await self.hangup(call_sid)

    async def transfer(self, call_sid: str, number: str, call_id: str) -> None:
        def act() -> None:
            leg = self.legs[call_sid]
            if leg.over.is_set():
                raise IntegrationError("twilio", "HTTP 400: call is not in-progress")
            leg.transfer = self.world.outside(self._ring_closer(leg))

        await self.request("transfer", act)

    async def _ring(self, leg: Leg, stream_token: str) -> None:
        """The lead's phone, from the first ring to the final status callback."""
        world, answer = self.world, leg.person.next_answer()
        world.note("rings", call_id=leg.call_id, answer=answer)
        await world.sleep(0 if answer == "instant" else 4)
        if answer == "silent":  # nothing is ever reported about this call
            return
        if answer in ("busy", "no-answer", "failed"):
            await world.serve(world.calls.twilio_status(leg.call_id, answer))
            return
        session = None
        if not leg.over.is_set():
            session = await world.serve(world.calls.attach_phone(leg.call_id, stream_token, leg.sid))
        if session is not None:
            policy, lead = leg.person.next_conversation()
            verdict = "machine_start" if answer == "machine" else "human"
            world.outside(self._report_answered_by(leg, verdict))
            await world.serve(world.calls.run(session, Line(policy, lead, leg)))
            if leg.transfer:
                await asyncio.wait({leg.transfer})
            else:  # the app or the lead hangs up; after a crash the network gives up on the silent line
                await world.wait(leg.over, 30)
        leg.over.set()
        await world.sleep(1)
        await world.serve(world.calls.twilio_status(leg.call_id, "completed", "60"))

    async def _report_answered_by(self, leg: Leg, verdict: str) -> None:
        await self.world.sleep(3)
        form = {"AnsweredBy": verdict}
        await self.world.serve(voice_api.machine_detection(leg.call_id, self.world.request, form))

    async def _ring_closer(self, leg: Leg) -> None:
        world, how = self.world, leg.person.closer
        world.note("closer_rings", call_id=leg.call_id, closer=how)
        await world.wait(leg.over, 6)
        if how == "lost":
            return
        if how in ("accepts", "voicemail") and not leg.over.is_set():
            await world.serve(voice_api.whisper(leg.call_id, world.request, {}))
            if how == "accepts":
                world.note("closer_accepts", call_id=leg.call_id)
                await world.serve(voice_api.whisper_accept(leg.call_id, world.request, {"Digits": "1"}))
            await world.wait(leg.over, 30)
        if not leg.over.is_set():
            status = {"accepts": "completed", "voicemail": "completed", "no_answer": "no-answer"}.get(how, "failed")
            form = {"DialCallStatus": status}
            await world.serve(voice_api.transfer_result(leg.call_id, world.request, form))
            leg.over.set()


# -------------------------------------------------------------------------- world
class WorldBus(EventBus):
    """Copies the application's events into the world's log."""

    def __init__(self, world: World) -> None:
        super().__init__()
        self.world = world

    async def publish(self, call_id: str, kind: str, data: dict[str, Any] | None = None) -> Any:
        published = await super().publish(call_id, kind, data)
        shown = {k: v for k, v in (data or {}).items() if k not in ("t", "ms", "checks", "twilio_sid", "path")}
        self.world.note(f"app:{kind}", call_id=call_id, **shown)
        return published


Converse = Callable[["World", CallSession, Line], Awaitable[Path | None]]


class World:
    """One simulated run. Use it as an async context manager."""

    def __init__(
        self,
        data_dir: Path,
        people: list[Person],
        start: datetime,
        faults: Faults,
        converse: Converse,
        *,
        registry_age_days: int = 5,
        time_scale: float = 1,
        **settings: Any,
    ) -> None:
        self.settings = EvalSettings(data_dir=data_dir, force_mocks=True, transfer_number=CLOSER, **settings)
        self.people, self.by_phone = people, {p.phone: p for p in people}
        self.faults, self._converse = faults, converse
        self._start, self._time_scale = start, time_scale  # live runs use a real loop with shorter waits
        self._offset, self._began = timedelta(), 0.0
        self.registry_date = start.date() - timedelta(days=registry_age_days)
        self.log: list[LogEntry] = []
        self.dials: list[Dial] = []
        self.calendar, self.email = SimCalendar(self), SimEmail(self)
        self.network = PhoneNetwork(self)
        self.integrations = Integrations(
            geo=SimGeocoder(self), solar=SimSolar(self), calendar=self.calendar, crm=SimCrm(self), email=self.email,
            slack=SimSlack(self), telephony=self.network)
        self.request: Any = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(s=self)))  # for voice_api
        self._outside: set[asyncio.Task] = set()  # survives a crash of the server
        self._serving: set[asyncio.Task] = set()
        self._restarting: asyncio.Task | None = None
        self.campaign_id: int | None = None

    # ------------------------------------------------------------------ time
    def clock(self) -> datetime:
        elapsed = asyncio.get_running_loop().time() - self._began
        return self._start + self._offset + timedelta(seconds=round(elapsed * self._time_scale, 3))

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds / self._time_scale)

    async def wait(self, event: asyncio.Event, seconds: float) -> None:
        """Until the event, but no longer than this."""
        try:
            await asyncio.wait_for(event.wait(), seconds / self._time_scale)
        except TimeoutError:
            pass

    def advance(self, **delta: float) -> None:
        self._offset += timedelta(**delta)

    # ------------------------------------------------------------- lifecycle
    async def __aenter__(self) -> World:
        self._previous_engine = db._engine
        self._began = asyncio.get_running_loop().time()
        self._outside.add(asyncio.current_task())
        db.init_db(self.settings.db_path)

        @event.listens_for(db._engine, "connect")
        def _no_fsync(connection: Any, _: Any) -> None:  # a power cut is not simulated, and fsync is slow
            connection.execute("PRAGMA synchronous=OFF")

        db._engine.dispose()
        self._load_people()
        self._boot()
        return self

    async def __aexit__(self, *_: Any) -> None:
        mine = asyncio.current_task()
        left = [t for t in self._tasks() if t is not mine]
        for task in left:
            task.cancel()
        await asyncio.gather(*left, return_exceptions=True)
        db._engine.dispose()
        db._engine = self._previous_engine

    def _load_people(self) -> None:
        now = self.clock()
        with db.session_scope() as s:
            rows = [db.Lead(name=p.name, phone=p.phone, email=p.email, address=p.address, state=p.state,
                            notes=p.notes, created_at=now) for p in self.people]
            s.add_all(rows)
            s.commit()
            for person, row in zip(self.people, rows, strict=True):
                person.lead_id = row.id
        for person in self.people:
            if person.consents:
                self.give_consent(person)
        listed = [p.phone[2:] for p in self.people if p.on_registry]
        path = self.settings.data_dir / "registry.txt"
        path.write_text("\n".join([*(f"{code}5550199" for code in AREA_CODES), *listed]))
        registry.load_file(path, list(AREA_CODES), self.registry_date, now=now)

    def give_consent(self, person: Person) -> None:
        now = self.clock()
        consent.record(person.lead_id, consent.ConsentInput(
            phone=person.phone, seller=self.settings.seller, source_url="https://example.com/form", captured_at=now,
            text="I agree to automated calls. Consent is not a condition of purchase.",
            ai_voice_disclosed=person.ai_voice_disclosed, not_condition_of_purchase=True), now=now)
        person.consents = True

    def _boot(self) -> None:
        self.bus = WorldBus(self)

        async def converse(session: CallSession, transport: Any) -> Path | None:
            line = transport or Line(*self.by_phone[session.lead.phone].next_conversation())
            return await self._converse(self, session, line)

        self.calls = CallService(self.settings, self.integrations, self.bus, self.clock, converse)
        self.runner = CampaignRunner(self.calls, self.clock, self.settings)

    # ----------------------------------------------------------------- tasks
    def outside(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._outside.add(task)
        return task

    async def serve[T](self, coro: Coroutine[Any, Any, T]) -> T | None:
        """Run a request inside the server. None if the server died before it could answer."""
        task = asyncio.create_task(coro)
        self._serving.add(task)
        try:
            await asyncio.wait({task})
        finally:
            self._serving.discard(task)
        return None if task.cancelled() else task.result()

    async def crash(self) -> None:
        """Called from inside the server: the process dies here. Never returns."""
        if self._restarting is None:
            self._restarting = self.outside(self._restart())
        await asyncio.Event().wait()

    async def restart(self) -> None:
        """Kill the server from outside and wait until the new one has recovered."""
        if self._restarting is None:
            self._restarting = self.outside(self._restart())
        await asyncio.wait({self._restarting})

    @staticmethod
    def _tasks() -> list[asyncio.Task]:
        """In order of creation: a set would be walked in a different order on every run."""
        return sorted(asyncio.all_tasks(), key=lambda t: int(t.get_name().rpartition("-")[2]))

    async def _restart(self) -> None:
        self.note("server_crashed")
        victims = [t for t in self._tasks() if t not in self._outside]
        for task in victims:
            task.cancel()
        await asyncio.gather(*victims, return_exceptions=True)
        self._boot()
        self._restarting = None  # from here on a fault can kill the new process too
        await self.serve(self.calls.recover())
        await self.serve(self._reconcile())
        self.note("server_restarted")

    async def _reconcile(self) -> None:
        self.runner.reconcile()

    def _busy(self) -> bool:
        me = asyncio.current_task()
        if self._restarting or self._serving or self.calls._tasks:
            return True
        if any(t is not me and not t.done() for t in self._outside):
            return True
        with db.session_scope() as s:
            return s.exec(select(func.count()).where(col(db.Call.status).in_(UNFINISHED))).one() > 0

    async def settle(self) -> None:
        """Let everything that is under way finish, with the server's periodic jobs running."""
        for _ in range(300):
            await self.sleep(5)
            await self.serve(self.calls.sweep(self.clock()))
            if self.campaign_id is not None:
                await self.serve(self.runner.tick())
            for task in [t for t in self._outside if t.done()]:
                self._outside.discard(task)
                task.result()  # an error inside the harness must not pass silently
            # A call can finish while a tick is starting another one; the next tick then applies its result.
            if not self._busy() and not self.claimed_items():
                return
        self.note("never_settled")

    # --------------------------------------------------------------- actions
    async def dial(self, person: Person, mode: str = "phone") -> str | None:
        """The operator presses Call. Returns the call id, or None if the server died."""
        result = await self.serve(self.calls.start(person.lead_id, mode))
        if result is None:
            return None
        self.note("start_result", call_id=result.call_id, status=result.status, reason=result.reason)
        if mode == "browser" and (session := self.calls.sessions.get(result.call_id)):
            self.outside(self.serve(self.calls.run(session, Line(*person.next_conversation()))))
        return result.call_id

    async def press_hang_up(self, call_id: str) -> None:
        try:
            await self.serve(self.calls.hangup(call_id))
        except KeyError:
            self.note("nothing_to_hang_up", call_id=call_id)

    async def retry(self, call_id: str) -> None:
        """The operator retries failed deliveries, but heeds the warning on an email that may have gone out."""
        call = db.get_call(call_id)
        if call is None or (call.delivery.get("email") or {}).get("in_doubt"):
            return
        try:
            await self.serve(self.calls.retry(call_id))
        except RetryRefused as e:
            self.note("retry_refused", call_id=call_id, reason=str(e))

    def start_campaign(self) -> None:
        now = self.clock()
        with db.write_session() as s:
            campaign = Campaign(name="Eval", status="running", mode="phone", max_concurrent=2, created_at=now)
            s.add(campaign)
            s.flush()
            self.campaign_id = campaign.id
            for person in self.people:
                enqueue(s, campaign, s.get_one(db.Lead, person.lead_id), now)

    def claimed_items(self) -> int:
        with db.session_scope() as s:
            return s.exec(select(func.count()).where(CampaignItem.status == ItemStatus.CLAIMED.value)).one()

    # ---------------------------------------------------------------- record
    def note(self, kind: str, *, phone: str = "", call_id: str = "", **data: Any) -> None:
        self.log.append(LogEntry(len(self.log) + 1, self.clock(), kind, phone, call_id, data))

    def record_dial(self, person: Person, call_id: str) -> None:
        now = self.clock()
        with db.session_scope() as s:
            decisions = select(AuditEntry).where(AuditEntry.call_id == call_id,
                                                 AuditEntry.kind == AuditKind.GATE_DECISION)
            entries = s.exec(decisions).all()
        allowed = bool(entries) and all(json.loads(e.data)["allowed"] is True for e in entries)
        problem = person.why_not_call(now, self.registry_date)
        if any(leg.person is person and leg.transfer and not leg.over.is_set() for leg in self.network.legs.values()):
            problem = problem or "they are being connected to a person right now"
        self.dials.append(Dial(now, person.phone, call_id, allowed, problem, person.opted_out_at is not None))
        self.note("dial", phone=person.phone, call_id=call_id)

    def opted_out(self, person: Person, how: str, call_id: str) -> None:
        self.note("lead_opts_out", phone=person.phone, call_id=call_id, how=how)
        person.opted_out_at = person.opted_out_at or self.clock()

    def tamper(self) -> None:
        """Someone with database access edits the audit log. The database must refuse."""
        try:
            with db.session_scope() as s:
                s.connection().exec_driver_sql("UPDATE audit_log SET data = '{}' WHERE seq = 1")
                s.commit()
        except Exception as e:
            self.note("tampering_refused", error=type(e).__name__)
        else:
            self.note("tampering_worked")

    def audit_ok(self) -> bool:
        return audit.verify().ok
