from sqlmodel import select

from leadagent import db
from leadagent.agent.prompt import build_system_prompt
from leadagent.agent.tools import build_tools, run_tool
from leadagent.integrations.base import IntegrationError


def events(kind=None):
    with db.session_scope() as s:
        rows = s.exec(select(db.Event).where(db.Event.call_id == "call1")).all()
    return [e for e in rows if kind is None or e.kind == kind]


async def test_qualification_happy_path(session):
    r = await run_tool(session, "verify_address", {"address": "4410 N 7th St, Phoenix, Arizona"})
    assert r["ok"] and r["in_service_area"] and r["state"] == "AZ"

    r = await run_tool(session, "estimate_savings", {"monthly_bill_usd": 220})
    assert r["ok"] and r["estimated_annual_savings_usd"] > 0 and r["meets_minimum_bill"]

    r = await run_tool(session, "check_availability", {})
    assert r["ok"] and len(r["slots"]) >= 2

    r = await run_tool(session, "book_appointment", {"slot_id": 1})
    assert r["ok"] and session.facts["appointment"]["id"].startswith("mock-")

    r = await run_tool(session, "end_call", {"disposition": "qualified"})
    assert session.disposition == "qualified"

    finished = events("tool_finished")
    assert [e.data["tool"] for e in finished] == [
        "verify_address", "estimate_savings", "check_availability", "book_appointment", "end_call"]
    assert all("ms" in e.data for e in finished)


async def test_out_of_area_address(session):
    r = await run_tool(session, "verify_address", {"address": "1 Main St, Columbus, Ohio"})
    assert r["ok"] and r["in_service_area"] is False


async def test_unknown_address(session):
    r = await run_tool(session, "verify_address", {"address": "nowhere"})
    assert r == {"ok": False, "error": "address not found", "hint": "ask them to repeat the street and city"}


async def test_estimate_without_verified_address_uses_lead_address(session):
    r = await run_tool(session, "estimate_savings", {"monthly_bill_usd": 150})
    assert r["ok"]


async def test_book_without_slots_fails_gracefully(session):
    r = await run_tool(session, "book_appointment", {"slot_id": 0})
    assert r["ok"] is False


async def test_integration_failure_is_contained(session):
    async def boom(*a, **k):
        raise IntegrationError("nrel_pvwatts", "HTTP 503")

    session.integrations.solar.estimate = boom
    await run_tool(session, "verify_address", {"address": "Phoenix, Arizona"})
    r = await run_tool(session, "estimate_savings", {"monthly_bill_usd": 150})
    assert r == {"ok": False, "error": "nrel_pvwatts unavailable"}
    assert events("tool_failed")[0].data["tool"] == "estimate_savings"


async def test_dnc_request_persists_and_wins_over_end_disposition(session, lead):
    await run_tool(session, "add_to_dnc", {})
    await run_tool(session, "end_call", {"disposition": "not_qualified"})
    assert lead.phone in db.dnc_phones()
    assert session.disposition == "dnc_request"


async def test_browser_transfer_is_simulated(session):
    r = await run_tool(session, "transfer_to_human", {"reason": "wants a person"})
    assert r["ok"] and "simulated" in r["status"] and session.disposition == "transferred"


async def test_ending_tool_handler_hangs_up(session):
    ended = []

    async def fake_end(reason):
        ended.append(reason)

    session.end_call = fake_end
    tools = {t.name: t for t in build_tools(session)}
    assert set(tools) >= {"verify_address", "estimate_savings", "end_call"}

    results = []

    class Params:
        arguments = {"disposition": "qualified"}

        async def result_callback(self, result, properties=None):
            results.append((result, properties))

    await tools["end_call"].handler(Params())
    assert ended == ["end_call"]
    assert results[0][1].run_llm is False


def test_prompt_mentions_disclosure_and_lead(session):
    p = build_system_prompt(session)
    assert "Maria" in p and "AI assistant" in p and "recorded" in p
