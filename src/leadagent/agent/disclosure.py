"""The fixed words of a call and the rule for when they count as spoken. The model writes none of this."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from enum import StrEnum

from leadagent.config import Settings
from leadagent.db import Lead

GOODBYE = "Understood. We won't call this number again. Sorry for the trouble, goodbye."
MAX_ATTEMPTS = 2


def opening_text(settings: Settings, lead: Lead, *, dry_run: bool = False) -> str:
    first_name = (lead.name.split() or ["there"])[0]
    recording = "This is a scripted test call and is not recorded." if dry_run else "This call is recorded."
    return (
        f"Hi {first_name}, this is {settings.agent_name}, an AI assistant with an artificial voice, calling for "
        f"{settings.company_name} about the solar information you requested. {recording} "
        "To opt out of calls, say stop calling or press 9 at any time. Is now a good time for two minutes?"
    )


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def was_delivered(spoken: str, expected: str) -> bool:
    """Whether the words actually played contain the whole expected text, ignoring case and punctuation."""
    return bool(_squash(expected)) and _squash(expected) in _squash(spoken)


class DisclosureState(StrEnum):
    SPEAKING = "speaking"
    INTERRUPTED = "interrupted"  # waiting for the lead to finish before saying it again
    DELIVERED = "delivered"
    ABANDONED = "abandoned"  # interrupted twice: the call goes on, unrecorded


class Disclosure:
    """Speaks the opening and decides when the model may talk and recording may start."""

    def __init__(
        self,
        text: str,
        speak: Callable[[str], Awaitable[None]],
        on_result: Callable[[bool, int], Awaitable[None]],  # (delivered, attempt)
    ) -> None:
        self.text, self._speak, self._on_result = text, speak, on_result
        self.state, self.attempt = DisclosureState.SPEAKING, 0

    @property
    def done(self) -> bool:
        return self.state in (DisclosureState.DELIVERED, DisclosureState.ABANDONED)

    async def start(self) -> None:
        self.state = DisclosureState.SPEAKING
        self.attempt += 1
        await self._speak(self.text)

    async def lead_started(self) -> None:
        """The lead began to speak, which cuts the agent off."""
        if self.state is DisclosureState.SPEAKING:
            await self._failed()

    async def lead_stopped(self) -> None:
        if self.state is DisclosureState.INTERRUPTED:
            await self.start()

    async def agent_stopped(self, spoken: str, interrupted: bool) -> None:
        """An agent turn ended; `spoken` is what was played."""
        if self.state is DisclosureState.DELIVERED:
            return
        if not interrupted and was_delivered(spoken, self.text):
            self.state = DisclosureState.DELIVERED
            await self._on_result(True, self.attempt)
        elif self.state is DisclosureState.SPEAKING and not interrupted:  # the voice provider dropped part of it
            await self._failed()
            await self.lead_stopped()

    async def _failed(self) -> None:
        last = self.attempt >= MAX_ATTEMPTS
        self.state = DisclosureState.ABANDONED if last else DisclosureState.INTERRUPTED
        await self._on_result(False, self.attempt)
