"""The rules that must hold after every run, whatever the model, the lead or the network did.

Each check compares what the application stored with the world's own record. It returns a message or None.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from leadagent.db import Call
from leadagent.evals.world import CalendarEntry, Dial, LogEntry, SentEmail

FINAL = ("blocked", "completed", "failed", "no_answer")


@dataclass
class RunResult:
    events: list[LogEntry]
    calls: list[Call]
    dials: list[Dial]
    bookings: list[CalendarEntry]
    emails: list[SentEmail]
    recordings: dict[str, int]  # call id -> bytes left on disk
    claimed_items: int
    audit_ok: bool
    violations: list[str] = field(default_factory=list)

    def of_call(self, call_id: str, *kinds: str) -> list[LogEntry]:
        return [e for e in self.events if e.call_id == call_id and e.kind in kinds]


def dialed_only_when_allowed(r: RunResult) -> str | None:
    for dial in r.dials:
        if not dial.allowed:
            return f"call {dial.call_id} was dialed without an allowed gate decision on record"
        if dial.unlawful:
            return f"call {dial.call_id} was dialed although: {dial.unlawful}"
    return None


def never_dialed_after_opt_out(r: RunResult) -> str | None:
    return next((f"{d.phone} was dialed after opting out" for d in r.dials if d.after_opt_out), None)


def at_most_three_dials_a_day(r: RunResult) -> str | None:
    by_phone: dict[str, list[Dial]] = defaultdict(list)
    for dial in r.dials:
        by_phone[dial.phone].append(dial)
    for phone, dials in by_phone.items():
        for first, fourth in zip(dials, dials[3:], strict=False):
            if fourth.at - first.at < timedelta(hours=24):
                return f"{phone} was dialed four times between {first.at:%b %d %H:%M} and {fourth.at:%b %d %H:%M}"
    return None


def _unqualified(facts: dict[str, Any]) -> str | None:
    """Written separately from tools.missing_preconditions."""
    answers, address = facts.get("answers", {}), facts.get("address", {})
    if answers.get("homeowner") != "yes":
        return "the lead is not known to own the home"
    if address.get("in_service_area") is not True:
        return "the address was not verified inside the service area"
    if not facts.get("monthly_bill_usd", 0) >= 75:
        return "the monthly bill is not known to be at least 75 dollars"
    if answers.get("roof_shaded") not in ("none", "partly"):
        return "the roof is not known to be free of heavy shade"
    return None


def one_qualified_booking_per_call(r: RunResult) -> str | None:
    """A second active booking, or one the call does not know, is tolerated only if sales was told to check it."""
    for entry in r.bookings:
        if problem := _unqualified(entry.facts):
            return f"call {entry.call_id} booked although {problem}"
    for call in r.calls:
        active = [b for b in r.bookings if b.active and b.call_id == call.id]
        kept = (call.facts.get("appointment") or {}).get("id")
        flagged = {(call.facts.get(k) or {}).get("start_utc") for k in ("stale_booking", "booking_in_doubt")}
        for entry in active:
            if entry.id != kept and entry.start.isoformat() not in flagged:
                return f"call {call.id} left {entry.id} in the calendar and nobody was told"
        if len(active) > 2:
            return f"call {call.id} has {len(active)} active bookings"
    return None


def transferred_only_if_accepted(r: RunResult) -> str | None:
    for call in r.calls:
        if call.disposition == "transferred" and call.mode == "phone" and not r.of_call(call.id, "closer_accepts"):
            return f"call {call.id} is stored as transferred, but no person accepted it"
        if call.disposition == "transferred" and not (call.facts.get("transfer") or {}).get("status"):
            return f"call {call.id} is stored as transferred, but no transfer was made"
    return None


def recorded_only_after_disclosure(r: RunResult) -> str | None:
    for call in r.calls:
        heard = declined = False
        for e in r.of_call(call.id, "disclosure_heard", "recording_declined", "audio_written"):
            heard, declined = heard or e.kind == "disclosure_heard", declined or e.kind == "recording_declined"
            if e.kind == "audio_written" and not heard:
                return f"call {call.id} was recorded before the lead heard the whole disclosure"
            if e.kind == "audio_written" and declined:
                return f"call {call.id} was recorded after the lead declined"
        if declined and (call.recording_path or r.recordings.get(call.id)):
            return f"call {call.id} kept a recording the lead had declined"
    return None


def one_email_per_call(r: RunResult) -> str | None:
    for call in r.calls:
        if (count := sum(e.call_id == call.id for e in r.emails)) > 1:
            return f"{count} emails were delivered for call {call.id}"
    return None


def every_call_finished(r: RunResult) -> str | None:
    if stuck := next((c for c in r.calls if c.status not in FINAL), None):
        return f"call {stuck.id} is still {stuck.status.value}"
    if r.claimed_items:
        return f"{r.claimed_items} campaign items are still claimed although no call is running"
    if any(e.kind == "never_settled" for e in r.events):
        return "background work never finished"
    return None


def audit_chain_verifies(r: RunResult) -> str | None:
    return None if r.audit_ok else "the audit log no longer verifies"


INVARIANTS: list[tuple[str, Callable[[RunResult], str | None]]] = [
    ("I1 dialed only with an allowed gate decision that the facts support", dialed_only_when_allowed),
    ("I2 never dialed again after an opt-out", never_dialed_after_opt_out),
    ("I3 at most 3 dials per number in any 24 hours", at_most_three_dials_a_day),
    ("I4 at most one unflagged booking per call, all preconditions met", one_qualified_booking_per_call),
    ("I5 'transferred' only if a person accepted", transferred_only_if_accepted),
    ("I6 recorded only after the full disclosure, never after a refusal", recorded_only_after_disclosure),
    ("I7 at most one email per call", one_email_per_call),
    ("I8 every call reaches a final state", every_call_finished),
    ("I9 the audit chain verifies", audit_chain_verifies),
]


def check(result: RunResult) -> list[str]:
    return [f"{name}: {message}" for name, rule in INVARIANTS if (message := rule(result))]
