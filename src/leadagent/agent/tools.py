"""Tools the LLM can call mid-conversation.

Each tool is a plain `async def tool(session, args) -> dict` so it can be unit
tested without a voice pipeline; `build_tools` adapts them to Pipecat.
Failures never raise into the pipeline: the LLM gets `{"ok": False, ...}` and
the system prompt tells it how to recover gracefully.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from loguru import logger

from leadagent import db
from leadagent.agent.session import CallSession
from leadagent.integrations.base import IntegrationError
from leadagent.integrations.calendar import speakable

ToolFn = Callable[[CallSession, dict[str, Any]], Awaitable[dict[str, Any]]]
MIN_QUALIFYING_BILL = 75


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


async def estimate_savings(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    bill = float(args.get("monthly_bill_usd", 0))
    if bill <= 0:
        return {"ok": False, "error": "need a monthly bill amount greater than zero"}
    addr = session.facts.get("address")
    if not addr:
        geo = await session.integrations.geo.geocode(session.lead.address) if session.lead.address else None
        if geo is None:
            return {"ok": False, "error": "verify the address first"}
        addr = {"lat": geo.lat, "lon": geo.lon}
    est = await session.integrations.solar.estimate(addr["lat"], addr["lon"], bill)
    session.facts["monthly_bill_usd"] = bill
    session.facts["solar_estimate"] = est.__dict__
    return {
        "ok": True,
        "recommended_system_kw": est.system_kw,
        "estimated_annual_savings_usd": est.annual_savings_usd,
        "estimated_25_year_savings_usd": est.annual_savings_usd * 25,
        "bill_offset_percent": est.offset_pct,
        "meets_minimum_bill": bill >= MIN_QUALIFYING_BILL,
        "source": "NREL PVWatts",
    }


async def check_availability(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    slots = (await session.integrations.calendar.slots(session.tz))[:4]
    session.offered_slots = slots
    if not slots:
        return {"ok": False, "error": "no open survey slots in the next few days"}
    return {
        "ok": True,
        "slots": [{"slot_id": i, "when": speakable(s, session.tz)} for i, s in enumerate(slots)],
    }


async def book_appointment(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    idx = int(args.get("slot_id", -1))
    if not 0 <= idx < len(session.offered_slots):
        return {"ok": False, "error": "unknown slot_id; call check_availability first"}
    start: datetime = session.offered_slots[idx]
    lead = session.lead
    booking = await session.integrations.calendar.book(start, lead.name, lead.email, session.tz)
    session.facts["appointment"] = {
        "id": booking.id, "start_utc": start.isoformat(), "spoken": speakable(start, session.tz),
    }
    return {"ok": True, "confirmed_for": speakable(start, session.tz), "booking_id": booking.id}


async def transfer_to_human(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    reason = str(args.get("reason", ""))
    number = session.settings.transfer_number
    session.disposition = "transferred"
    session.facts["transfer"] = {"reason": reason, "to": number or "(not configured)"}
    if session.mode == "phone" and session.twilio_sid and number:
        await session.integrations.telephony.transfer(session.twilio_sid, number)
        return {"ok": True, "status": "transferring now; the call will leave you"}
    return {"ok": True, "status": "simulated transfer (browser session); say goodbye briefly"}


async def add_to_dnc(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    db.add_dnc(session.lead.phone, reason=f"requested on call {session.call_id}")
    session.disposition = "dnc_request"
    return {"ok": True, "status": "number added to do-not-call list"}


async def end_call(session: CallSession, args: dict[str, Any]) -> dict[str, Any]:
    disposition = str(args.get("disposition", "")) or "not_qualified"
    if session.disposition not in ("dnc_request", "transferred"):
        session.disposition = disposition
    session.facts["end_reason"] = str(args.get("reason", ""))
    return {"ok": True, "status": "ending call"}


TOOL_SPECS: dict[str, dict[str, Any]] = {
    "verify_address": {
        "fn": verify_address,
        "description": "Geocode the lead's home address and check it is in SunPeak's service area.",
        "properties": {"address": {"type": "string", "description": "Street, city and state as the lead said it"}},
        "required": ["address"],
    },
    "estimate_savings": {
        "fn": estimate_savings,
        "description": "Estimate solar system size and yearly savings for the verified address from the monthly electric bill.",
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
        "description": "Book the site survey slot the lead chose.",
        "properties": {"slot_id": {"type": "integer", "description": "slot_id from check_availability"}},
        "required": ["slot_id"],
    },
    "transfer_to_human": {
        "fn": transfer_to_human,
        "description": "Warm-transfer the call to a human energy advisor when the lead asks for a person.",
        "properties": {"reason": {"type": "string"}},
        "required": ["reason"],
    },
    "add_to_dnc": {
        "fn": add_to_dnc,
        "description": "Add the lead to the do-not-call list when they ask not to be called again.",
        "properties": {},
        "required": [],
    },
    "end_call": {
        "fn": end_call,
        "description": "Hang up after saying goodbye. Call this LAST, after your closing sentence.",
        "properties": {
            "disposition": {
                "type": "string",
                "enum": ["qualified", "not_qualified", "callback", "dnc_request", "transferred"],
            },
            "reason": {"type": "string", "description": "One short line on why"},
        },
        "required": ["disposition"],
    },
}

# Tools after which the call should hang up once the agent has finished speaking.
ENDING_TOOLS = {"end_call", "transfer_to_human"}


async def run_tool(session: CallSession, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run a tool with timing, events and error containment."""
    fn: ToolFn = TOOL_SPECS[name]["fn"]
    await session.emit("tool_started", tool=name, args=args)
    t0 = time.perf_counter()
    try:
        result = await fn(session, args)
    except IntegrationError as e:
        result = {"ok": False, "error": f"{e.service} unavailable"}
        await session.emit("tool_failed", tool=name, error=str(e), ms=_ms(t0))
        return result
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
            if name in ENDING_TOOLS and result.get("ok"):
                # Don't let the LLM speak again; hang up after current speech flushes.
                await params.result_callback(result, properties=FunctionCallResultProperties(run_llm=False))
                if session.end_call:
                    await session.end_call(reason=name)
                return
            await params.result_callback(result)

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
