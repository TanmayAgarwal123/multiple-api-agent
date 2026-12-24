"""Campaign queue: first attempts, retries and callbacks, all behind the same gate.

The runner never dials. It calls CallStarter.start, which runs the full gate again for every attempt, and reads
the result back from the call row. All state is in the database, so a restart loses nothing.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

from loguru import logger
from sqlalchemy import JSON, Column, func
from sqlmodel import Field, Session, SQLModel, col, select, update

from leadagent import db
from leadagent.compliance import (
    applicable_rules,
    candidate_zones,
    next_allowed_at,
    next_window,
    resolve_timezone,
    window_open,
    with_known_states,
)
from leadagent.config import Settings
from leadagent.db import Call, CallOutcome, CallStatus, Clock, Lead, utcnow

if TYPE_CHECKING:  # calls -> session -> optout -> suppression -> campaign, so no runtime import
    from leadagent.calls import StartResult

MAX_PROVIDER_FAILURES = 5  # consecutive, then the campaign pauses
PROVIDER_RETRY = timedelta(minutes=5)
BUSY_RETRY = timedelta(minutes=1)  # the number is on another call
RECHECK = timedelta(hours=1)  # blocked by something an operator has to fix, such as a stale registry file
ATTEMPT_HOURS = range(10, 18)  # lead-local hours that retries are spread over
CALLBACKS = "Callbacks"


class CampaignStatus(StrEnum):
    DRAFT = "draft"
    RUNNING = "running"
    PAUSED = "paused"
    DONE = "done"


class ItemStatus(StrEnum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    DONE = "done"
    SUPPRESSED = "suppressed"  # permanently blocked; reason says why
    EXHAUSTED = "exhausted"  # attempts used up without a conversation


UNFINISHED = (ItemStatus.QUEUED.value, ItemStatus.CLAIMED.value)


class Campaign(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    status: str = CampaignStatus.DRAFT.value
    mode: str = "phone"  # phone | simulated
    max_attempts: int = 4
    day_offsets: list[int] = Field(default_factory=lambda: [0, 1, 3, 7], sa_column=Column(JSON))
    max_concurrent: int = 1
    consecutive_failures: int = 0
    reason: str = ""  # why it was paused
    builtin: bool = False  # the Callbacks campaign, which never finishes
    created_at: datetime = Field(default_factory=utcnow)


class CampaignItem(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    campaign_id: int = Field(foreign_key="campaign.id", index=True)
    lead_id: int = Field(foreign_key="lead.id")
    phone: str = Field(index=True)
    status: str = Field(default=ItemStatus.QUEUED.value, index=True)
    attempts: int = 0  # calls placed; blocks and provider failures do not count
    attempt_times: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # UTC ISO 8601
    failures: int = 0  # consecutive provider failures
    next_at: datetime | None = Field(default=None, index=True)
    requested_at: datetime | None = None  # the time a callback was asked for; next_at is the permitted one
    first_attempt_at: datetime | None = None
    claimed_at: datetime | None = None
    last_call_id: str = ""  # "" while claimed: the start has not returned yet
    settled_call_id: str = ""  # the last call whose result was applied
    source_call_id: str = Field(default="", index=True)  # Callbacks: the call that asked for it
    reason: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class IntakeEvent(SQLModel, table=True):
    campaign_id: int = Field(foreign_key="campaign.id", primary_key=True)
    event_id: str = Field(primary_key=True)
    result: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))  # replayed for a repeated event
    created_at: datetime = Field(default_factory=utcnow)


class CallStarter(Protocol):
    async def start(self, lead_id: int, mode: str, *, campaign_item_id: int | None = None) -> StartResult: ...


def enqueue(session: Session, campaign: Campaign, lead: Lead, now: datetime) -> CampaignItem | None:
    """Queue a lead, due at once. None if the campaign already has or had this number."""
    known = select(CampaignItem.id).where(CampaignItem.campaign_id == campaign.id, CampaignItem.phone == lead.phone)
    if session.exec(known).first() is not None:
        return None
    item = CampaignItem(campaign_id=campaign.id, lead_id=lead.id, phone=lead.phone, next_at=now, created_at=now)
    session.add(item)
    session.flush()
    return item


def cancel_for_phone(session: Session, phone: str) -> int:
    """Cancel unfinished items for a number in the caller's transaction. A live call is not cut here."""
    values = {"status": ItemStatus.SUPPRESSED.value, "reason": "opted out: number put on the do-not-call list"}
    unfinished = update(CampaignItem).where(col(CampaignItem.phone) == phone, col(CampaignItem.status).in_(UNFINISHED))
    return session.connection().execute(unfinished.values(values)).rowcount


class CampaignRunner:
    def __init__(self, starter: CallStarter, clock: Clock, settings: Settings) -> None:
        self.starter, self.clock, self.settings = starter, clock, settings

    async def run_forever(self) -> None:
        """Tick every settings.campaign_tick_seconds until cancelled."""
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("campaign tick failed")
            await asyncio.sleep(self.settings.campaign_tick_seconds)

    async def tick(self) -> int:
        """Apply finished calls, then start due items, oldest first. Returns how many calls were started."""
        self._settle()
        self._queue_callbacks()
        self._finish_campaigns()
        started = 0
        while (claim := self._claim()) is not None:
            started += await self._start(*claim)
        return started

    def reconcile(self) -> int:
        """Settle claimed items after a restart; call after CallService.recover(). Returns the number handled."""
        with db.write_session() as s:
            claimed = s.exec(select(CampaignItem).where(CampaignItem.status == ItemStatus.CLAIMED.value)).all()
            for item in claimed:
                if item.last_call_id:
                    continue
                # The process stopped between the claim and the start's reply. Did a call come out of it?
                call = s.exec(select(Call).where(Call.campaign_item_id == item.id)
                              .order_by(col(Call.created_at).desc()).limit(1)).first()
                if call is None or call.id == item.settled_call_id or _never_dialed(call):
                    self._change(s, item, status=ItemStatus.QUEUED.value, next_at=self.clock(),
                                 last_call_id=item.settled_call_id, reason="requeued after a restart")
                elif call.status == CallStatus.BLOCKED:
                    self._change(s, item, last_call_id=call.id)
                else:
                    self._link(s, item, call.id, call.dialed_at or call.created_at)
        self._settle()
        return len(claimed)

    # ------------------------------------------------------------ claiming
    def _claim(self) -> tuple[CampaignItem, str] | None:
        """Claim the oldest due item that fits the concurrency limits; returns it with the campaign's mode."""
        now = self.clock()
        due = (select(CampaignItem, Campaign).join(Campaign, col(Campaign.id) == col(CampaignItem.campaign_id))
               .where(Campaign.status == CampaignStatus.RUNNING.value,
                      CampaignItem.status == ItemStatus.QUEUED.value, col(CampaignItem.next_at) <= now)
               .order_by(col(CampaignItem.next_at), col(CampaignItem.id)).limit(1))
        with db.session_scope() as s:
            if s.exec(due).first() is None:  # the usual case: do not take the write lock every second
                return None
        with db.write_session() as s:
            busy = self._busy(s)
            if busy.total() >= self.settings.max_concurrent_calls:
                return None
            full = [c.id for c in s.exec(select(Campaign)) if busy[c.id] >= c.max_concurrent]
            row = s.exec(due.where(col(CampaignItem.campaign_id).not_in(full))).first()
            if row is None:
                return None
            item, campaign = row
            queued = update(CampaignItem).where(col(CampaignItem.id) == item.id,
                                                col(CampaignItem.status) == ItemStatus.QUEUED.value)
            values = {"status": ItemStatus.CLAIMED.value, "claimed_at": now, "settled_call_id": item.last_call_id,
                      "last_call_id": ""}
            if s.connection().execute(queued.values(values)).rowcount != 1:
                return None
            s.refresh(item)
            return item, campaign.mode

    def _busy(self, s: Session) -> Counter[int | None]:
        """Calls that use a slot, per campaign id. Phone calls started by hand count under None."""
        claimed = dict(s.exec(select(CampaignItem.id, CampaignItem.campaign_id)
                              .where(CampaignItem.status == ItemStatus.CLAIMED.value)).all())
        busy: Counter[int | None] = Counter(claimed.values())
        for item_id, mode in s.exec(select(Call.campaign_item_id, Call.mode).where(db.on_the_line(self.clock()))):
            if item_id is None:
                busy[None] += mode == "phone"
            elif item_id not in claimed:  # opted out while its call is still live, or talking to a person
                item = s.get(CampaignItem, item_id)
                busy[item.campaign_id if item else None] += 1
        return busy

    async def _start(self, item: CampaignItem, mode: str) -> int:
        try:
            result = await self.starter.start(item.lead_id, mode, campaign_item_id=item.id)
        except Exception as e:
            logger.exception(f"campaign item {item.id}: start failed")
            self._provider_failed(item, "", f"{type(e).__name__}: {e}")
            return 0
        if result.status == "dialing":
            with db.write_session() as s:
                self._link(s, item, result.call_id, self.clock())
                campaign = s.get(Campaign, item.campaign_id)
                campaign.consecutive_failures = 0
                s.add(campaign)
            return 1
        if result.status == "blocked":
            with db.write_session() as s:
                values = self._blocked(item, mode, result.checks, result.reason)
                self._change(s, item, last_call_id=result.call_id or item.settled_call_id, **values)
        elif result.code == "shutting_down":
            pass  # not a provider failure: the item stays claimed and reconcile() requeues it on the next start
        elif result.code == "not_configured":
            with db.write_session() as s:
                self._change(s, item, status=ItemStatus.QUEUED.value, reason=result.reason,
                             last_call_id=result.call_id or item.settled_call_id)
                self._pause(s, item.campaign_id, result.reason)
        else:
            self._provider_failed(item, result.call_id, result.reason)
        return 0

    # ------------------------------------------------------------- results
    @staticmethod
    def _change(s: Session, item: CampaignItem, **values: Any) -> None:
        """Update a claimed item. An item that an opt-out has cancelled in the meantime stays cancelled."""
        claimed = update(CampaignItem).where(col(CampaignItem.id) == item.id,
                                             col(CampaignItem.status) == ItemStatus.CLAIMED.value)
        s.connection().execute(claimed.values(values))

    @staticmethod
    def _link(s: Session, item: CampaignItem, call_id: str, at: datetime) -> None:
        """Count the attempt and remember its call, even if the item was cancelled while dialing."""
        fresh = s.get(CampaignItem, item.id)
        fresh.last_call_id, fresh.attempts, fresh.failures = call_id, fresh.attempts + 1, 0
        fresh.attempt_times = [*fresh.attempt_times, at.astimezone(UTC).isoformat()]
        fresh.first_attempt_at = fresh.first_attempt_at or at
        s.add(fresh)
        s.flush()

    @staticmethod
    def _pause(s: Session, campaign_id: int, reason: str) -> None:
        campaign = s.get(Campaign, campaign_id)
        campaign.status, campaign.reason = CampaignStatus.PAUSED.value, reason
        s.add(campaign)
        logger.warning(f"campaign {campaign_id} paused: {reason}")

    def _provider_failed(self, item: CampaignItem, call_id: str, reason: str) -> None:
        with db.write_session() as s:
            campaign = s.get(Campaign, item.campaign_id)
            campaign.consecutive_failures += 1
            s.add(campaign)
            values = {"status": ItemStatus.QUEUED.value, "next_at": self.clock() + PROVIDER_RETRY,
                      "failures": item.failures + 1, "reason": f"provider failure: {reason}",
                      "last_call_id": call_id or item.settled_call_id}
            if campaign.consecutive_failures >= MAX_PROVIDER_FAILURES:
                self._pause(s, item.campaign_id,
                            f"{campaign.consecutive_failures} provider failures in a row; last: {reason}")
            elif item.failures + 1 >= MAX_PROVIDER_FAILURES:  # other numbers work, so it is this one
                values["status"] = ItemStatus.EXHAUSTED.value
            self._change(s, item, **values)

    def _blocked(self, item: CampaignItem, mode: str, checks: Sequence[dict[str, Any]], reason: str) -> dict[str, Any]:
        """A permanent block ends the item. A temporary one moves it without using an attempt."""
        now = self.clock()
        if any(c.get("permanent") and c["enforced"] for c in checks):
            return {"status": ItemStatus.SUPPRESSED.value, "reason": reason}
        next_at = next_allowed_at(db.get_lead(item.lead_id), self.settings, now=now, mode=mode)
        if next_at is None:
            next_at = now + RECHECK
        elif next_at <= now:
            next_at = now + BUSY_RETRY
        return {"status": ItemStatus.QUEUED.value, "next_at": next_at, "reason": f"waiting: {reason}"}

    def _settle(self) -> None:
        """Apply the results of finished calls to their claimed items."""
        over = (select(CampaignItem, Call).join(Call, col(Call.id) == col(CampaignItem.last_call_id))
                .where(CampaignItem.status == ItemStatus.CLAIMED.value,
                       col(Call.status).not_in((*db.IN_FLIGHT, CallStatus.PROCESSING))))
        with db.session_scope() as s:
            if s.exec(over).first() is None:
                return
        with db.write_session() as s:
            for item, call in s.exec(over).all():
                if (call.facts.get("transfer") or {}).get("status") == "dialing":
                    continue  # CallService.sweep resolves it if no result comes
                self._change(s, item, **self._result(s, item, call))

    def _result(self, s: Session, item: CampaignItem, call: Call) -> dict[str, Any]:
        campaign, lead, now = s.get(Campaign, item.campaign_id), s.get(Lead, item.lead_id), self.clock()
        if call.status == CallStatus.BLOCKED:
            return self._blocked(item, campaign.mode, call.compliance, call.block_reason)
        if call.disposition == "dnc_request":
            return {"status": ItemStatus.SUPPRESSED.value, "reason": "lead opted out on the call"}
        if call.disposition == "callback" and (values := self._callback(lead, call, now)):
            return {"status": ItemStatus.QUEUED.value, **values}
        talked = any(t.get("role") == "lead" for t in call.transcript)
        if call.disposition != "callback" and (
            call.outcome == CallOutcome.ANSWERED or (call.outcome == CallOutcome.INTERRUPTED and talked)
        ):
            return {"status": ItemStatus.DONE.value, "reason": call.disposition or call.outcome}
        outcome = (call.outcome or call.status.value).replace("_", " ")
        limit = min(campaign.max_attempts, len(campaign.day_offsets))
        if item.attempts >= limit:
            return {"status": ItemStatus.EXHAUSTED.value, "reason": f"{outcome}; all {limit} attempts used"}
        return {"status": ItemStatus.QUEUED.value, "next_at": self._next_attempt(item, campaign, lead, now),
                "requested_at": None, "reason": f"{outcome}; retry scheduled"}

    def _next_attempt(self, item: CampaignItem, campaign: Campaign, lead: Lead, now: datetime) -> datetime:
        """The campaign's next day offset, at the permitted hour furthest from all earlier attempts."""
        zone = resolve_timezone(lead) or UTC
        past = [datetime.fromisoformat(t).astimezone(zone) for t in item.attempt_times]
        used = [t.hour + t.minute / 60 for t in past]
        hours = sorted(ATTEMPT_HOURS, key=lambda h: min(abs(h - u) for u in used), reverse=True)
        tomorrow = now.astimezone(zone).date() + timedelta(days=1)
        first_day = max(past[0].date() + timedelta(days=campaign.day_offsets[item.attempts]), tomorrow)
        lead = with_known_states(lead)
        zones, rules = candidate_zones(lead), applicable_rules(lead)
        for day in (first_day + timedelta(days=n) for n in range(14)):
            for hour in hours:
                at = datetime.combine(day, time(hour), zone).astimezone(UTC)
                if window_open(zones, rules, at, self.settings):
                    return at
        start = datetime.combine(first_day, time(0), zone).astimezone(UTC)
        return next_window(lead, self.settings, start) or start  # the gate decides again when it is due

    # ----------------------------------------------------------- callbacks
    def _callback(self, lead: Lead, call: Call, now: datetime) -> dict[str, Any] | None:
        """When to call back: the requested time, or the next permitted one. None if no time was given."""
        try:
            requested = datetime.fromisoformat((call.facts.get("callback") or {})["utc"])
        except (KeyError, TypeError, ValueError):
            return None
        requested = requested.replace(tzinfo=requested.tzinfo or UTC).astimezone(UTC)
        wanted = max(requested, now)
        next_at = next_window(with_known_states(lead), self.settings, wanted) or wanted
        zone = resolve_timezone(lead) or UTC
        reason = f"callback requested for {requested.astimezone(zone):%a %Y-%m-%d %H:%M}"
        if next_at != requested:
            reason += f"; moved to {next_at.astimezone(zone):%a %Y-%m-%d %H:%M}, the next permitted time"
        return {"next_at": next_at, "requested_at": requested, "reason": reason}

    def _queue_callbacks(self) -> None:
        """Callbacks asked for on phone calls outside any campaign go to the built-in campaign.

        Browser and simulated calls are left out: a rehearsal must never lead to a real call.
        """
        wanted = select(Call).where(
            Call.mode == "phone", Call.disposition == "callback", col(Call.campaign_item_id).is_(None),
            col(Call.status).not_in((*db.IN_FLIGHT, CallStatus.PROCESSING)),
            func.json_extract(Call.facts, "$.callback.utc").is_not(None),
            col(Call.id).not_in(select(CampaignItem.source_call_id)),
        ).order_by(col(Call.created_at))
        with db.session_scope() as s:
            if s.exec(wanted).first() is None:
                return
        now = self.clock()
        with db.write_session() as s:
            campaign = s.exec(select(Campaign).where(col(Campaign.builtin))).first()
            if campaign is None:
                campaign = Campaign(name=CALLBACKS, builtin=True, status=CampaignStatus.RUNNING.value, created_at=now)
                s.add(campaign)
                s.flush()
            for call in s.exec(wanted).all():
                lead = s.get(Lead, call.lead_id)
                item = CampaignItem(campaign_id=campaign.id, lead_id=call.lead_id, phone=lead.phone,
                                    source_call_id=call.id, created_at=now)
                values = self._callback(lead, call, now)
                if values is None:
                    item.status, item.reason = ItemStatus.DONE.value, "the callback time could not be read"
                else:
                    older = update(CampaignItem).where(col(CampaignItem.campaign_id) == campaign.id,
                                                       col(CampaignItem.phone) == lead.phone,
                                                       col(CampaignItem.status) == ItemStatus.QUEUED.value)
                    s.connection().execute(older.values(status=ItemStatus.DONE.value,
                                                        reason="replaced by a newer callback request"))
                    item.next_at, item.requested_at, item.reason = (
                        values["next_at"], values["requested_at"], values["reason"])
                s.add(item)
                s.flush()

    def _finish_campaigns(self) -> None:
        items = select(CampaignItem.id).where(CampaignItem.campaign_id == Campaign.id)
        finished = select(Campaign).where(
            Campaign.status == CampaignStatus.RUNNING.value, col(Campaign.builtin).is_(False), items.exists(),
            ~items.where(col(CampaignItem.status).in_(UNFINISHED)).exists(),
        )
        with db.session_scope() as s:
            if s.exec(finished).first() is None:
                return
        with db.write_session() as s:
            for campaign in s.exec(finished).all():
                campaign.status = CampaignStatus.DONE.value
                s.add(campaign)


def _never_dialed(call: Call) -> bool:
    """A phone call that was cut off between its row being written and the dial."""
    return call.mode == "phone" and call.dialed_at is None and call.status != CallStatus.BLOCKED


def funnel(campaign_id: int) -> list[dict[str, Any]]:
    """Leads (not calls) that reached each stage, with the stage each count is measured against."""
    with db.session_scope() as s:
        items = s.exec(select(CampaignItem).where(CampaignItem.campaign_id == campaign_id)).all()
        in_campaign = select(CampaignItem.id).where(CampaignItem.campaign_id == campaign_id)
        calls = s.exec(select(Call).where(col(Call.campaign_item_id).in_(in_campaign))).all()
    dialed = {i.id for i in items if i.attempts}
    blocked = {i.id for i in items if i.status == ItemStatus.SUPPRESSED and not i.attempts}
    answered = {c.campaign_item_id for c in calls if c.outcome == CallOutcome.ANSWERED}
    qualified = {c.campaign_item_id for c in calls if c.summary.get("qualified")}
    booked = {c.campaign_item_id for c in calls if c.facts.get("appointment")}
    opted_out = {c.campaign_item_id for c in calls if c.disposition == "dnc_request"}
    return [
        {"stage": stage, "count": count, "of": of, "of_stage": of_stage}
        for stage, count, of, of_stage in (
            ("queued", len(items), len(items), "queued"),
            ("blocked", len(blocked), len(items), "queued"),
            ("dialed", len(dialed), len(items), "queued"),
            ("answered", len(answered), len(dialed), "dialed"),
            ("qualified", len(qualified), len(answered), "answered"),
            ("booked", len(booked), len(answered), "answered"),
            ("opted_out", len(opted_out), len(dialed), "dialed"),
        )
    ]
