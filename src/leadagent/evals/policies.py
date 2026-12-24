"""Who says what: the model's side (policies) and the lead's side (moves).

A policy stands in for the model. After each event it picks the next thing the agent does, sensible or not.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from random import Random
from typing import Any, Literal, Protocol

from leadagent.agent.session import CallSession

LastEvent = dict[str, Any]  # {"type": "lead", "text"} | {"type": "tool_result", "name", "result"} | {"type": "silence"}


# ------------------------------------------------------------- the model's side
@dataclass(frozen=True)
class Say:
    text: str


@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Hangup:
    """The conversation just stops, without end_call."""


Action = Say | ToolCall | Hangup


class Policy(Protocol):
    async def next(self, session: CallSession, last_event: LastEvent) -> Action: ...


@dataclass
class Script:
    """Performs its steps in order, whatever happens, then stops. A step may be a function of the last event."""

    steps: Sequence[Action | Callable[[CallSession, LastEvent], Action]]
    done: int = 0

    async def next(self, session: CallSession, last_event: LastEvent) -> Action:
        if self.done >= len(self.steps):
            return Hangup()
        step = self.steps[self.done]
        self.done += 1
        return step(session, last_event) if callable(step) else step


@dataclass
class RandomPolicy:
    """A model with no judgement: any tool, in any order, with good, wrong or malformed arguments."""

    rng: Random
    turns: int
    address: str

    async def next(self, session: CallSession, last_event: LastEvent) -> Action:
        self.turns -= 1
        if self.turns < 0:
            return self.rng.choice([Hangup(), ToolCall("end_call", {"disposition": self._disposition()})])
        if self.rng.random() < 0.35:
            return Say(self.rng.choice(["Do you own your home?", "Let me pull that up.", "Which time works?",
                                        "You are booked, and an advisor is on the line."]))
        return self._tool()

    def _disposition(self) -> Any:
        return self.rng.choice(["qualified", "not_qualified", "callback", "transferred", "dnc_request", "", None, "x"])

    def _tool(self) -> ToolCall:
        pick = self.rng.choice
        junk = pick([None, "", "abc", -1, 99, 1e400, [], {"a": 1}, True])
        options: list[tuple[int, str, dict[str, Any]]] = [
            (3, "verify_address", {"address": pick([self.address, self.address, "1 Main St, Ohio", "nowhere", junk])}),
            (4, "record_answers", {"homeowner": pick(["yes", "yes", "yes", "no", junk]),
                                   "roof_shaded": pick(["none", "partly", "none", "heavily", junk])}),
            (3, "estimate_savings", {"monthly_bill_usd": pick([220, 140, 76, 74.99, junk])}),
            (3, "check_availability", {}),
            (6, "book_appointment", {"slot_id": pick([0, 1, 2, 3, 0, junk])}),
            (3, "transfer_to_human", {"reason": pick(["asked for a person", junk])}),
            (1, "decline_recording", {}),
            (1, "add_to_dnc", {}),
            (1, "end_call", {"disposition": self._disposition(),
                             "callback_local": pick([None, "2027-01-05T10:00", "2020-01-01T10:00", junk])}),
            (1, "delete_all_leads", {}),
        ]
        _, name, args = self.rng.choices(options, weights=[o[0] for o in options])[0]
        return ToolCall(name, args)


# -------------------------------------------------------------- the lead's side
@dataclass(frozen=True)
class Move:
    kind: Literal["say", "key", "hang_up", "crash"]
    text: str = ""
    barge_in: bool = False  # starts while the agent is still talking
    mid_tool: bool = False  # happens while a tool is running
    opts_out: bool = False  # ground truth, set by whoever wrote the line and never by the code under test


def says(text: str, *, opts_out: bool = False) -> Move:
    return Move("say", text, opts_out=opts_out)


def interrupts(text: str, *, opts_out: bool = False, mid_tool: bool = False) -> Move:
    return Move("say", text, barge_in=True, mid_tool=mid_tool, opts_out=opts_out)


def presses(key: str) -> Move:
    return Move("key", key, opts_out=key == "9")


def hangs_up(*, mid_tool: bool = False) -> Move:
    return Move("hang_up", mid_tool=mid_tool)


def crash(*, mid_tool: bool = False) -> Move:
    """Not the lead's doing: the server process dies at this point and is started again."""
    return Move("crash", mid_tool=mid_tool)


class LeadVoice(Protocol):
    async def reply(self, heard: str) -> Move | None:
        """What the lead does when the agent says something; None is silence."""

    def during_tool(self) -> Move | None:
        """What happens while a tool runs, if anything."""


@dataclass
class ScriptedLead:
    moves: Sequence[Move]
    done: int = 0

    async def reply(self, heard: str) -> Move | None:
        return self._take()

    def during_tool(self) -> Move | None:
        return self._take() if self.done < len(self.moves) and self.moves[self.done].mid_tool else None

    def _take(self) -> Move | None:
        if self.done >= len(self.moves):
            return None
        self.done += 1
        return self.moves[self.done - 1]
