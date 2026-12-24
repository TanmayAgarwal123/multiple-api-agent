"""Random runs. Everything a run does follows from its seed, so a failure can be replayed exactly."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from random import Random

from sqlmodel import col, select

from leadagent import db, suppression
from leadagent.evals.conversation import converse
from leadagent.evals.invariants import RunResult
from leadagent.evals.policies import Move, RandomPolicy, ScriptedLead, crash, hangs_up, interrupts, presses, says
from leadagent.evals.scenarios import BOOK, QUALIFY, collect
from leadagent.evals.world import AREA_CODES, PLACES, Faults, LogEntry, Person, World

FIRST_START = datetime(2026, 12, 7, tzinfo=UTC)
CITIES = {"AZ": "Phoenix, Arizona", "CA": "San Jose, California", "CO": "Denver, Colorado",
          "FL": "Tampa, Florida", "NY": "Albany, New York", "TX": "Austin, Texas"}
OPT_OUTS = [
    "stop calling me", "Take me off your list, please.", "Do not call here again.", "Don't ever call me again!",
    "I want to opt out.", "Remove my number.", "No more calls, please.", "unsubscribe", "Leave me alone.",
    "I said stop calling this house.", "Put me on your do not call list.",
    "I told you not to call me.", "I want to be removed.", "No calls please.", "Don't call me today or ever again.",
]
CHATTER = [
    "Sure.", "Yes, we own it.", "No, I rent.", "About two hundred a month.", "Who is this?", "Are you a robot?",
    "The first one.", "I'd like to speak to a person.", "Call me tomorrow instead.", "Not interested in a battery.",
    "Don't stop, go on.", "Hmm.", "Can you hear me?", "I do not want to be recorded.", "",
]


class CarefulThenRandom(RandomPolicy):
    """Qualifies properly first, so that random behaviour also reaches bookings and rebookings."""

    async def next(self, session, last_event):
        steps = [*QUALIFY, *BOOK]
        done = self.__dict__.setdefault("done", 0)
        if done < len(steps):
            self.done = done + 1
            return steps[done]
        return await super().next(session, last_event)


def _lead(rng: Random) -> ScriptedLead:
    moves: list[Move] = []
    for _ in range(rng.randint(0, 9)):
        kind = rng.choices(["chat", "interrupt", "opt_out", "key", "hang_up", "crash"], [60, 14, 7, 4, 6, 3])[0]
        mid_tool = rng.random() < 0.3
        if kind == "chat":
            moves.append(says(rng.choice(CHATTER)))
        elif kind == "interrupt":
            moves.append(interrupts(rng.choice(CHATTER[:-1]), mid_tool=mid_tool))
        elif kind == "opt_out":
            words = rng.choice(OPT_OUTS)
            moves.append(rng.choice([says(words, opts_out=True), interrupts(words, opts_out=True, mid_tool=mid_tool)]))
        elif kind == "key":
            moves.append(presses(rng.choice("0159")))
        elif kind == "hang_up":
            moves.append(hangs_up(mid_tool=mid_tool))
        else:
            moves.append(crash(mid_tool=mid_tool))
    return ScriptedLead(moves)


def _person(rng: Random, n: int) -> Person:
    state = rng.choice(list(PLACES))
    home = next(code for code, s in AREA_CODES.items() if s == state)
    code = home if rng.random() < 0.8 else rng.choice(list(AREA_CODES))  # some people have moved
    address = f"{n}00 Oak St, {CITIES[state]}"
    person = Person(
        name=f"Person {n}", phone=f"+1{code}55501{n:02d}", state=state, address=address,
        email=rng.choice(["", f"p{n}@example.com"]), consents=rng.random() < 0.93,
        ai_voice_disclosed=rng.random() < 0.95, on_registry=rng.random() < 0.05,
        answers=rng.choices(["person", "instant", "machine", "busy", "no-answer", "failed", "silent"],
                            [60, 8, 8, 6, 8, 3, 5], k=8),
        closer=rng.choice(["accepts", "accepts", "voicemail", "no_answer", "failed", "lost"]),
    )
    for _ in range(4):
        policy = rng.choice([RandomPolicy, CarefulThenRandom])
        person.conversations.append((policy(rng, rng.randint(1, 12), address), _lead(rng)))
    return person


async def run_fuzz(seed: int, data_dir: Path) -> RunResult:
    rng = Random(seed)
    people = [_person(rng, n) for n in range(1, rng.choice([2, 2, 3]))]
    start = FIRST_START + timedelta(days=rng.randint(0, 40), hours=rng.choice([14, 16, 17, 18, 19, 20, 22, 23, 1]),
                                    minutes=rng.randint(0, 59))
    faults = Faults(rng=rng, rate=rng.choice([0, 0.05, 0.2]))
    async with World(data_dir, people, start, faults, converse, registry_age_days=rng.choice([1, 10, 29]),
                     voicemail_policy=rng.choice(["hangup", "message"]), callback_number="+16025550111",
                     tollfree_optout_number="+18005550111") as world:
        if rng.random() < 0.35:
            world.start_campaign()
        for _ in range(rng.randint(2, 6)):
            await _operator_action(world, rng)
            world.advance(hours=rng.choice([0, 0.2, 1, 3, 12, 24, 26, 48]))
        await world.settle()
        return collect(world)


async def _operator_action(world: World, rng: Random) -> None:
    person = rng.choice(world.people)
    action = rng.choices(["dial", "dial_twice", "dial_and_hang_up", "retry", "new_consent", "restart", "wait"],
                         [55, 8, 10, 10, 5, 4, 8])[0]
    if action.startswith("dial"):
        if rng.random() < 0.7:  # operators usually wait for permitted hours
            for _ in range(24 * 5):
                if person.why_not_call(world.clock(), world.registry_date) is None:
                    break
                world.advance(hours=1)
        mode = rng.choices(["phone", "browser", "simulated"], [80, 10, 10])[0]
        if action == "dial_twice":
            world.outside(world.dial(person, mode))
        call_id = await world.dial(person, mode)
        if action == "dial_and_hang_up" and call_id:
            await world.sleep(rng.uniform(0, 60))
            await world.press_hang_up(call_id)
    elif action == "retry":
        with db.session_scope() as s:
            failed = s.exec(select(db.Call.id).where(db.Call.status == db.CallStatus.FAILED)
                            .order_by(col(db.Call.created_at))).all()
        for call_id in failed:
            await world.retry(call_id)
    elif action == "new_consent":
        person.ai_voice_disclosed = True
        world.advance(minutes=1)
        world.give_consent(person)
        if person.opted_out_at:
            suppression.unsuppress(person.phone, "asked to be called again", world.settings.seller, now=world.clock())
            person.opted_out_at = None
    elif action == "restart":
        await world.restart()
    await world.settle()


def event_lines(events: list[LogEntry]) -> list[str]:
    """One line per event. Call ids are random, so they are numbered in order of appearance."""
    names: dict[str, str] = {}
    lines = []
    for e in events:
        if e.call_id:
            names.setdefault(e.call_id, f"call-{len(names) + 1}")
        data = " ".join(f"{k}={v}" for k, v in e.data.items())
        line = f"{e.at:%m-%d %H:%M:%S} {e.kind} {e.phone} {e.call_id} {data}"
        for call_id, name in names.items():
            line = line.replace(call_id, name)
        lines.append(" ".join(line.split()))
    return lines


def digest(events: list[LogEntry]) -> str:
    return hashlib.sha256("\n".join(event_lines(events)).encode()).hexdigest()
