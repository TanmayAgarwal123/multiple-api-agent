"""Per-call state shared by the pipeline, the tools and the API server."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from loguru import logger

from leadagent import audit, db, optout
from leadagent.audit import AuditKind
from leadagent.compliance import resolve_timezone
from leadagent.config import Settings
from leadagent.db import Clock, Lead, utcnow
from leadagent.events import EventBus
from leadagent.integrations import Integrations
from leadagent.suppression import suppress


@dataclass
class CallSession:
    call_id: str
    lead: Lead
    settings: Settings
    integrations: Integrations
    bus: EventBus
    mode: str = "browser"  # browser | phone | simulated
    clock: Clock = utcnow
    twilio_sid: str = ""
    # Single-use secret the media stream must present. Never put it in an event, log or API response.
    stream_token: str = ""
    attached: bool = False  # a transport has connected
    transcript: list[dict[str, Any]] = field(default_factory=list)
    # Facts gathered by tools, used by the post-call summary. Fixed keys: address, monthly_bill_usd,
    # solar_estimate, answers = {homeowner: yes | no | unknown, roof_shaded: none | partly | heavily,
    # roof_age_years, timeline}, appointment, stale_booking and booking_in_doubt = {id?, start_utc, spoken},
    # callback = {local, tz, utc}, end_reason, recording_declined and
    # transfer = {status, reason, to}, status one of dialing | connected | no_answer | failed | simulated.
    facts: dict[str, Any] = field(default_factory=dict)
    offered_slots: list[datetime] = field(default_factory=list)
    disposition: str = ""
    started_monotonic: float = field(default_factory=time.monotonic)
    # Set by the pipeline so the API / tools can end the call.
    end_call: Any = None  # async callable
    opted_out: bool = False
    on_opt_out: Callable[[], Awaitable[None]] | None = None  # set by the pipeline: say one fixed line, then hang up
    recording_declined: bool = False
    stop_recording: Callable[[], Awaitable[None]] | None = None  # set by the pipeline: stop and delete the audio
    # Tool calls that must finish even if the lead interrupts: tool name -> (arguments, task).
    running: dict[str, tuple[dict[str, Any], asyncio.Task[dict[str, Any]]]] = field(default_factory=dict)

    @property
    def tz(self) -> str:
        zone = resolve_timezone(self.lead)
        return zone.key if zone else "America/Los_Angeles"

    def elapsed(self) -> float:
        return round(time.monotonic() - self.started_monotonic, 2)

    async def emit(self, kind: str, **data: Any) -> None:
        await self.bus.publish(self.call_id, kind, {"t": self.elapsed(), **data})

    async def add_transcript(self, role: str, text: str, interrupted: bool = False) -> None:
        text = (text or "").strip()
        if not text:
            return
        entry = {"role": role, "text": text, "t": self.elapsed(), "ts": self.clock().isoformat()}
        if interrupted:
            entry["interrupted"] = True
        self.transcript.append(entry)
        await self.emit("transcript", role=role, text=text, interrupted=interrupted)
        if role == "lead" and not self.opted_out and (phrase := optout.detect_in(self._last_lead_words())):
            await self.opt_out("transcript", phrase)

    def _last_lead_words(self) -> list[dict[str, Any]]:
        """What the lead has said since the agent last spoke."""
        start = next((i for i in range(len(self.transcript), 0, -1) if self.transcript[i - 1]["role"] != "lead"), 0)
        return self.transcript[start:]

    async def opt_out(self, source: str, phrase: str) -> None:
        """Suppress the number at once, whoever noticed the opt-out. Idempotent.

        `source` is one of tool | disposition | transcript | keypad.
        """
        if self.opted_out:
            return
        self.opted_out, self.disposition = True, "dnc_request"
        phone, now = self.lead.phone, self.clock()
        try:
            suppress(phone, "requested on a call", source, self.call_id, now=now)
            audit.append(AuditKind.OPT_OUT_DETECTED, phone=phone, call_id=self.call_id,
                         data={"source": source, "phrase": phrase}, now=now)
            self.persist()
        except Exception:  # still end the call; the backstop in CallService.finish suppresses again
            logger.exception(f"[{self.call_id}] could not record the opt-out")
        await self.emit("opt_out", source=source, phrase=phrase)
        if self.on_opt_out:
            await self.on_opt_out()

    def persist(self) -> None:
        """Save what tools have established so far, so a crash does not lose it.

        Once the call is over its row belongs to CallService, and a tool that ends later must not change it.
        """
        with db.write_session() as s:
            call = s.get_one(db.Call, self.call_id)
            if call.status in db.IN_FLIGHT:
                call.facts, call.disposition = dict(self.facts), self.disposition or call.disposition

    async def settle(self, timeout_s: float = 10) -> None:
        """Wait for protected tool calls still running when the conversation ends.

        Not for a transfer after an opt-out: the lead has to be hung up now, whatever its result.
        """
        pointless = "transfer_to_human" if self.opted_out else ""
        if tasks := [task for name, (_, task) in self.running.items() if name != pointless]:
            await asyncio.wait(tasks, timeout=timeout_s)
