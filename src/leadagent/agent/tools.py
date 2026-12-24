"""Tools the LLM can call mid-conversation.

Each tool is a plain `async def tool(session, args) -> dict` so it can be unit
tested without a voice pipeline; `build_tools` adapts them to Pipecat.
Failures never raise into the pipeline: the LLM gets `{"ok": False, ...}` and
the system prompt tells it how to recover gracefully.

The model only proposes. Whether a booking, transfer or disposition is allowed is decided here,
from facts recorded by earlier tools.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from loguru import logger

from leadagent import audit
from leadagent.agent.session import CallSession
from leadagent.audit import AuditKind
from leadagent.compliance import E164
from leadagent.integrations.base import IntegrationError
from leadagent.integrations.calendar import BookingInDoubt, speakable

ToolFn = Callable[[CallSession, dict[str, Any]], Awaitable[dict[str, Any]]]
MIN_QUALIFYING_BILL = 75
MAX_PLAUSIBLE_BILL = 10_000
NO_CONFIRMATION = "none; confirm by phone"
OFFER_CALLBACK = "nobody can take the call right now; offer a callback"


def missing_preconditions(facts: dict[str, Any]) -> list[str]:
    """What still has to be established before a site survey may be booked."""
    answers, address = facts.get("answers") or {}, facts.get("address")
    checks = {
        "homeowner": answers.get("homeowner") == "yes",
        "verified_address": bool(address),
        "in_service_area": bool(address and address.get("in_service_area")),
        "minimum_bill": (facts.get("monthly_bill_usd") or 0) >= MIN_QUALIFYING_BILL,
        "roof_not_heavily_shaded": answers.get("roof_shaded") in ("none", "partly"),
    }
    return [name for name, ok in checks.items() if not ok]


def disqualified(facts: dict[str, Any]) -> bool:
    """True when the lead's own answers rule them out, as opposed to a question not asked yet."""
    answers, address = facts.get("answers") or {}, facts.get("address")
    bill = facts.get("monthly_bill_usd")
    return (
        answers.get("homeowner") == "no"
        or answers.get("roof_shaded") == "heavily"
        or bool(address and not address.get("in_service_area"))
        or (bill is not None and bill < MIN_QUALIFYING_BILL)
    )


async def verify_address(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    address = str(args.get("address", "")).strip()
    geo = await session.integrations.geo.geocode(address)
    if geo is None:
        return {"ok": False, "error": "address not found", "hint": "ask them to repeat the street and city"}
    in_area = geo.state in session.settings.service_states
    session.facts["address"] = {
        "input": address, "formatted": geo.formatted, "state": geo.state,
        "lat": geo.lat, "lon": geo.lon, "in_service_area": in_area,
    }
    return {"ok": True, "formatted_address": geo.formatted, "state": geo.state, "in_service_area": in_area}


async def record_answers(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    answers: dict[str, Any] = {}
    for name in ("homeowner", "roof_shaded"):
        if args.get(name) is None:
            continue
        value = str(args[name]).strip().lower()
        allowed = TOOL_SPECS["record_answers"]["properties"][name]["enum"]
        if value not in allowed:
            return {"ok": False, "error": f"{name} must be one of {', '.join(allowed)}"}
        answers[name] = value
    if args.get("roof_age_years") is not None:
        age = _number(args["roof_age_years"])
        if age is None or not 0 <= age <= 200:
            return {"ok": False, "error": "roof_age_years must be a number of years"}
        answers["roof_age_years"] = age
    if args.get("timeline"):
        answers["timeline"] = str(args["timeline"])[:200]
    if not answers:
        return {"ok": False, "error": "nothing to record"}
    session.facts["answers"] = {**session.facts.get("answers", {}), **answers}
    return {"ok": True, "recorded": answers, "still_missing_to_book": missing_preconditions(session.facts)}


async def estimate_savings(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    bill = _number(args.get("monthly_bill_usd"))
    if bill is None or not 0 < bill <= MAX_PLAUSIBLE_BILL:
        return {"ok": False, "error": "need a realistic monthly bill amount greater than zero"}
    session.facts["monthly_bill_usd"] = bill  # stated by the lead, so it counts even if the estimate fails
    addr = session.facts.get("address")
    if not addr:
        return {"ok": False, "error": "verify the address first"}
    rate, rate_source = session.settings.electricity_rate_usd_per_kwh, "assumption, not this state's actual rate"
    state_rate = session.settings.state_electricity_rates.get(addr["state"])
    if state_rate and state_rate.source.strip():
        rate, rate_source = state_rate.usd_per_kwh, state_rate.source
    solar = session.integrations.solar
    est = await solar.estimate(addr["lat"], addr["lon"], bill, rate)
    basis = {
        "source": "mock" if solar.mode == "mock" else "NREL PVWatts",
        "assumed_rate": rate,
        "rate_source": rate_source,
    }
    session.facts["solar_estimate"] = {**est.__dict__, **basis}
    return {
        "ok": True,
        "recommended_system_kw": est.system_kw,
        "estimated_annual_savings_usd": est.annual_savings_usd,
        "caveat": "before system cost and financing",
        "bill_offset_percent": est.offset_pct,
        "meets_minimum_bill": bill >= MIN_QUALIFYING_BILL,
        **basis,
    }


async def check_availability(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    slots = (await session.integrations.calendar.slots(session.tz, now=session.clock()))[:4]
    session.offered_slots = slots
    if not slots:
        return {"ok": False, "error": "no open survey slots in the next few days"}
    return {
        "ok": True,
        "slots": [{"slot_id": i, "when": speakable(s, session.tz)} for i, s in enumerate(slots)],
    }


async def book_appointment(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    facts, lead, calendar = session.facts, session.lead, session.integrations.calendar
    if missing := missing_preconditions(facts):
        return {"ok": False, "error": "not qualified to book yet", "missing": missing}
    idx = _number(args.get("slot_id"))
    if idx is None or idx != int(idx) or not 0 <= idx < len(session.offered_slots):
        return {"ok": False, "error": "unknown slot_id; call check_availability first"}
    start: datetime = session.offered_slots[int(idx)]
    when = speakable(start, session.tz)
    current = facts.get("appointment")
    if current and current["start_utc"] == start.isoformat():
        return {"ok": True, "confirmed_for": current["spoken"], "booking_id": current["id"]}
    if facts.get("booking_in_doubt") or facts.get("stale_booking"):
        return {"ok": False, "error": "booking needs a person",
                "hint": "say a specialist will call to confirm the time"}

    email = lead.email or session.settings.booking_fallback_email
    # Saved before each request to the provider: if this process dies, sales still learns what to check.
    facts["booking_in_doubt"] = {"start_utc": start.isoformat(), "spoken": when}
    session.persist()
    try:
        booking = await calendar.book(start, lead.name, email, session.tz)
    except (BookingInDoubt, TimeoutError, httpx.TimeoutException) as e:
        logger.warning(f"[{session.call_id}] booking in doubt: {e!r}")
        return {"ok": False, "error": "booking not confirmed",
                "hint": "do not book again; say a person will confirm the time"}
    except IntegrationError:  # refused or never sent, so nothing was booked
        del facts["booking_in_doubt"]
        raise
    del facts["booking_in_doubt"]
    facts["appointment"] = {"id": booking.id, "start_utc": start.isoformat(), "spoken": when}
    if not lead.email:
        facts["appointment"]["confirmation"] = NO_CONFIRMATION
    if current:
        facts["stale_booking"] = current
        session.persist()
        try:
            await calendar.cancel(current["id"])
            del facts["stale_booking"]
        except Exception as e:
            logger.warning(f"[{session.call_id}] could not cancel booking {current['id']}: {e!r}")
            await session.emit("stale_booking", booking_id=current["id"])
    result = {"ok": True, "confirmed_for": when, "booking_id": booking.id}
    return result if lead.email else {**result, "confirmation": NO_CONFIRMATION}


async def transfer_to_human(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    number, facts = session.settings.transfer_number, session.facts
    transfer = facts.get("transfer") or {}
    if transfer.get("status") in ("dialing", "connected"):
        return {"ok": True, "status": "already transferring"}
    transfer = {"status": "simulated", "reason": str(args.get("reason", ""))[:200], "to": number or "(not configured)"}
    if session.mode != "phone":
        facts["transfer"], session.disposition = transfer, "transferred"
        return {"ok": True, "status": "simulated transfer (no phone call); say goodbye briefly"}

    # The disposition stays open until the closer accepts; see CallService.transfer_resolved.
    facts["transfer"] = {**transfer, "status": "failed"}
    if not session.twilio_sid or not E164.fullmatch(number):
        return {"ok": False, "error": "no transfer number is available", "hint": OFFER_CALLBACK}
    facts["transfer"] = {**transfer, "status": "dialing"}
    session.persist()  # the whisper to the closer reads it
    try:
        await session.integrations.telephony.transfer(session.twilio_sid, number, session.call_id)
    except Exception as e:
        logger.warning(f"[{session.call_id}] transfer failed: {e!r}")
        if facts["transfer"]["status"] == "dialing":  # a closer can have accepted although the reply was lost
            facts["transfer"] = {**transfer, "status": "failed"}
            return {"ok": False, "error": "transfer failed", "hint": OFFER_CALLBACK}
    if session.opted_out and facts["transfer"]["status"] != "connected":  # while the request was under way
        facts["transfer"] = {**transfer, "status": "failed"}
        await session.integrations.telephony.hangup(session.twilio_sid)
        return {"ok": False, "error": "lead opted out"}
    return {"ok": True, "status": "transferring now; the call will leave you"}


async def add_to_dnc(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    await session.opt_out("tool", "")
    return {"ok": True, "status": "number added to do-not-call list"}


async def decline_recording(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    if not session.recording_declined:
        session.recording_declined = session.facts["recording_declined"] = True
        if session.stop_recording:
            await session.stop_recording()
        audit.append(AuditKind.RECORDING_DECLINED, phone=session.lead.phone, call_id=session.call_id, data={},
                     now=session.clock())
        await session.emit("recording_declined")
    return {"ok": True, "status": "not recording; any audio already saved is deleted. Tell them so and continue"}


def _parse_callback(session: CallSession, text: str) -> dict[str, str] | None:
    """A future time in the lead's timezone, or None if it is malformed, past or skipped by a clock change."""
    zone, now = ZoneInfo(session.tz), session.clock()
    try:
        naive = datetime.strptime(text.strip(), "%Y-%m-%dT%H:%M")
    except ValueError:
        return None
    if naive > (now + timedelta(days=365)).replace(tzinfo=None):
        return None
    utc = naive.replace(tzinfo=zone).astimezone(UTC)
    if utc <= now or utc.astimezone(zone).replace(tzinfo=None) != naive:
        return None
    return {"local": naive.strftime("%Y-%m-%dT%H:%M"), "tz": session.tz, "utc": utc.isoformat()}


async def end_call(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    facts, disposition = session.facts, str(args.get("disposition", ""))
    if disposition == "dnc_request":
        await session.opt_out("disposition", "")
    elif disposition == "callback" and args.get("callback_local") and not session.opted_out:
        callback = _parse_callback(session, str(args["callback_local"]))
        if callback is None:
            return {"ok": False, "error": "callback_local must be a future local time like 2026-12-08T14:30",
                    "hint": "ask again when to call back"}
        facts["callback"] = callback

    transferred = (facts.get("transfer") or {}).get("status") in ("simulated", "connected")
    if not session.opted_out and not transferred:
        if disposition == "transferred":  # claimed, but nobody accepted a transfer
            disposition = "callback"
        elif disposition == "qualified" and disqualified(facts):
            disposition = "not_qualified"
        elif disposition not in DISPOSITIONS:
            disposition = "incomplete"
        session.disposition = disposition
    facts["end_reason"] = str(args.get("reason", ""))[:500]
    return {"ok": True, "status": "ending call"}


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


DISPOSITIONS = ("qualified", "not_qualified", "callback", "dnc_request")

TOOL_SPECS: dict[str, dict[str, Any]] = {
    "verify_address": {
        "fn": verify_address,
        "description": "Geocode the lead's home address and check it is in SunPeak's service area.",
        "properties": {"address": {"type": "string", "description": "Street, city and state as the lead said it"}},
        "required": ["address"],
    },
    "record_answers": {
        "fn": record_answers,
        "description": "Store what the lead said about their home. Call it after each answer; send only what was said.",
        "properties": {
            "homeowner": {"type": "string", "enum": ["yes", "no", "unknown"], "description": "Do they own the home?"},
            "roof_shaded": {"type": "string", "enum": ["none", "partly", "heavily"]},
            "roof_age_years": {"type": "number"},
            "timeline": {"type": "string", "description": "When they hope to go solar"},
        },
        "required": [],
    },
    "estimate_savings": {
        "fn": estimate_savings,
        "description": "Estimate system size and yearly savings for the verified address from the monthly bill.",
        "properties": {"monthly_bill_usd": {"type": "number", "description": "Average monthly electric bill in USD"}},
        "required": ["monthly_bill_usd"],
    },
    "check_availability": {
        "fn": check_availability,
        "description": "Get open slots for a free in-home site survey.",
        "properties": {},
        "required": [],
    },
    "book_appointment": {
        "fn": book_appointment,
        "description": "Book the site survey slot the lead chose, or move it to another slot.",
        "properties": {"slot_id": {"type": "integer", "description": "slot_id from check_availability"}},
        "required": ["slot_id"],
    },
    "transfer_to_human": {
        "fn": transfer_to_human,
        "description": "Transfer the call to a human energy advisor when the lead asks for a person.",
        "properties": {"reason": {"type": "string"}},
        "required": ["reason"],
    },
    "add_to_dnc": {
        "fn": add_to_dnc,
        "description": "Add the lead to the do-not-call list when they ask not to be called again.",
        "properties": {},
        "required": [],
    },
    "decline_recording": {
        "fn": decline_recording,
        "description": "Stop recording and delete the audio when the lead does not want to be recorded.",
        "properties": {},
        "required": [],
    },
    "end_call": {
        "fn": end_call,
        "description": "Hang up after saying goodbye. Call this LAST, after your closing sentence.",
        "properties": {
            "disposition": {
                "type": "string",
                "enum": list(DISPOSITIONS),
            },
            "callback_local": {
                "type": "string",
                "description": "With 'callback': when to call back, in their local time, as YYYY-MM-DDTHH:MM",
            },
            "reason": {"type": "string", "description": "One short line on why"},
        },
        "required": ["disposition"],
    },
}

# Tools after which the call should hang up once the agent has finished speaking.
ENDING_TOOLS = {"end_call", "transfer_to_human"}
# Tools that change something outside this process. A barge-in must not cancel them half way.
PROTECTED_TOOLS = {"add_to_dnc", "book_appointment", "decline_recording", "end_call", "transfer_to_human"}


async def run_tool(session: CallSession, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run a tool with timing, events and error containment.

    Cancelling the caller does not cancel a protected tool. The same call made again meanwhile joins
    the running one; a different call to the same tool waits its turn.
    """
    if name not in PROTECTED_TOOLS:
        return await _run(session, name, args)
    while running := session.running.get(name):
        running_args, task = running
        result = await asyncio.shield(task)
        if running_args == args:
            return result
    task = asyncio.create_task(_run(session, name, args))
    session.running[name] = (args, task)
    task.add_done_callback(lambda _: session.running.pop(name, None))
    return await asyncio.shield(task)


async def _run(session: CallSession, name: str, args: dict[str, Any]) -> dict[str, Any]:
    await session.emit("tool_started", tool=name, args=args)
    t0 = time.perf_counter()
    try:
        if name not in TOOL_SPECS:
            result = {"ok": False, "error": f"no tool named {name}"}
        elif session.opted_out and name != "end_call":
            result = {"ok": False, "error": "lead opted out"}
        else:
            fn: ToolFn = TOOL_SPECS[name]["fn"]
            try:
                result = await fn(session, args)
            except Exception:
                session.persist()  # a tool can establish something before it fails
                raise
        session.persist()
    except IntegrationError as e:
        await session.emit("tool_failed", tool=name, error=str(e), ms=_ms(t0))
        return {"ok": False, "error": f"{e.service} unavailable"}
    except Exception as e:  # never let a tool bug kill the call
        logger.exception(f"tool {name} crashed")
        await session.emit("tool_failed", tool=name, error=f"{type(e).__name__}: {e}", ms=_ms(t0))
        return {"ok": False, "error": "internal error"}
    await session.emit("tool_finished", tool=name, result=result, ms=_ms(t0), ok=result.get("ok", True))
    return result


def _ms(t0: float) -> int:
    return round((time.perf_counter() - t0) * 1000)


def build_tools(session: CallSession) -> list[Any]:
    """Pipecat FunctionSchemas whose handlers call `run_tool`."""
    from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
    from pipecat.frames.frames import FunctionCallResultProperties

    def make_handler(name: str):
        async def handler(params) -> None:
            result = await run_tool(session, name, dict(params.arguments or {}))
            if not session.opted_out and not (name in ENDING_TOOLS and result.get("ok")):
                await params.result_callback(result)
                return
            # Don't let the LLM speak again; hang up after current speech flushes.
            await params.result_callback(result, properties=FunctionCallResultProperties(run_llm=False))
            if session.opted_out and session.on_opt_out:
                return  # already saying the fixed goodbye and hanging up
            if session.end_call:
                await session.end_call(reason=name)

        return handler

    return [
        FunctionSchema(
            name=name,
            description=spec["description"],
            properties=spec["properties"],
            required=spec["required"],
            handler=make_handler(name),
        )
        for name, spec in TOOL_SPECS.items()
    ]
