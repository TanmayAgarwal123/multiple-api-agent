"""Dry run: a scripted conversation that exercises the real tools, event stream
and post-call delivery without any voice provider. Labeled 'simulated' everywhere.
Useful for development, CI, and showing the system before voice keys exist.
"""

from __future__ import annotations

import asyncio

from leadagent.agent.session import CallSession
from leadagent.agent.tools import run_tool


async def run_dry_run(session: CallSession) -> None:
    pace = session.settings.dry_run_pace_seconds
    lead = session.lead
    first = lead.name.split(" ")[0]
    s = session.settings

    async def agent(text: str) -> None:
        await asyncio.sleep(pace)
        await session.add_transcript("agent", text)

    async def person(text: str) -> None:
        await asyncio.sleep(pace)
        await session.add_transcript("lead", text)

    await session.emit("call_connected", mode="simulated")
    await agent(f"Hi {first}, this is {s.agent_name}, an AI assistant calling from {s.company_name} about the solar "
                "info you requested. This call is recorded for quality. Do you have two minutes?")
    await person("Sure, go ahead.")
    await agent("Great. First, do you own your home?")
    await person("Yes, we bought it about six years ago.")
    await agent(f"Perfect. Is the address still {lead.address}?")
    await person("Yep, that's right.")
    r = await run_tool(session, "verify_address", {"address": lead.address})
    if not r.get("ok") or not r.get("in_service_area"):
        await agent("Thanks for checking. Unfortunately we don't serve that area yet, so I'll let you go. Have a great day!")
        await run_tool(session, "end_call", {"disposition": "not_qualified", "reason": "outside service area"})
        return
    await agent("Got it, you're in our service area. Roughly what's your average monthly electric bill?")
    await person("Around two hundred dollars, more in the summer.")
    await agent("Let me run the numbers for your roof.")
    r = await run_tool(session, "estimate_savings", {"monthly_bill_usd": 200})
    if r.get("ok"):
        await agent(f"Good news: a {r['recommended_system_kw']} kilowatt system could save you about "
                    f"{r['estimated_annual_savings_usd']:,} dollars a year. That's an estimate. How old is your roof, "
                    "and is it heavily shaded?")
    else:
        await agent("A specialist will follow up with exact savings. How old is your roof, and is it heavily shaded?")
    await person("Roof's about eight years old, not much shade.")
    await agent("And when are you hoping to go solar?")
    await person("In the next couple of months if the numbers work.")
    r = await run_tool(session, "check_availability", {})
    if r.get("ok") and len(r["slots"]) >= 2:
        a, b = r["slots"][0]["when"], r["slots"][1]["when"]
        await agent(f"Sounds like a great fit. I can book a free site survey: {a}, or {b}. Which works?")
        await person("The second one works.")
        r = await run_tool(session, "book_appointment", {"slot_id": 1})
        await agent(f"You're booked for {r.get('confirmed_for', b)}. You'll get a confirmation shortly. "
                    f"Thanks {first}, have a great day!")
        await run_tool(session, "end_call", {"disposition": "qualified", "reason": "booked site survey"})
    else:
        await agent("A specialist will reach out to schedule your survey. Thanks for your time!")
        await run_tool(session, "end_call", {"disposition": "qualified", "reason": "no slots; manual scheduling"})
