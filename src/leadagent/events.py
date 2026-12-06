"""Event bus: every step of a call is persisted and streamed to the dashboard."""

from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

from leadagent.db import Event, session_scope


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    async def publish(self, call_id: str, kind: str, data: dict[str, Any] | None = None) -> Event:
        event = Event(call_id=call_id, kind=kind, data=data or {})
        with session_scope() as s:
            s.add(event)
            s.commit()
            s.refresh(event)
        payload = serialize_event(event)
        logger.info(f"[{call_id}] {kind} {data or ''}")
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:  # slow dashboard tab: drop rather than block a call
                pass
        return event


def serialize_event(e: Event) -> dict[str, Any]:
    return {"id": e.id, "call_id": e.call_id, "ts": e.ts.isoformat(), "kind": e.kind, "data": e.data}
