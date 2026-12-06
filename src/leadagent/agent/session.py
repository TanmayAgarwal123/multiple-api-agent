"""Per-call state shared by the pipeline, the tools and the API server."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from leadagent.compliance import resolve_timezone
from leadagent.config import Settings
from leadagent.db import Lead
from leadagent.events import EventBus
from leadagent.integrations import Integrations


@dataclass
class CallSession:
    call_id: str
    lead: Lead
    settings: Settings
    integrations: Integrations
    bus: EventBus
    mode: str = "browser"  # browser | phone
    twilio_sid: str = ""
    transcript: list[dict[str, Any]] = field(default_factory=list)
    # Facts gathered by tools, used by the post-call summary.
    facts: dict[str, Any] = field(default_factory=dict)
    offered_slots: list[datetime] = field(default_factory=list)
    disposition: str = ""
    started_monotonic: float = field(default_factory=time.monotonic)
    # Set by the pipeline so the API / tools can end the call.
    end_call: Any = None  # async callable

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
        entry = {"role": role, "text": text, "t": self.elapsed(), "ts": datetime.now(UTC).isoformat()}
        if interrupted:
            entry["interrupted"] = True
        self.transcript.append(entry)
        await self.emit("transcript", role=role, text=text, interrupted=interrupted)
