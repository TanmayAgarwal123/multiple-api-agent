import asyncio
import json

import httpx
import pytest
import respx
from sqlmodel import select

from leadagent import db
from leadagent.agent.prompt import build_system_prompt
from leadagent.agent.tools import build_tools, run_tool
from leadagent.audit import AuditEntry
from leadagent.compliance import evaluate_lead
from leadagent.integrations.base import IntegrationError
from leadagent.integrations.calendar import BookingInDoubt, CalComCalendar, MockCalendar
from leadagent.integrations.telephony import RecordingMockTelephony

CLOSER = "+16025550100"


def events(kind=None):
    with db.session_scope() as s:
        rows = s.exec(select(db.Event).where(db.Event.call_id == "call1")).all()
    return [e for e in rows if kind is None or e.kind == kind]


async def test_qualification_happy_path(session):
    r = await run_tool(session, "verify_address", {"address": "4410 N 7th St, Phoenix, Arizona"})
    assert r["ok"] and r["in_service_area"] and r["state"] == "AZ"

    r = await run_tool(session, "estimate_savings", {"monthly_bill_usd": 220})
    assert r["ok"] and r["estimated_annual_savings_usd"] > 0 and r["meets_minimum_bill"]

    r = await run_tool(session, "record_answers", {"homeowner": "yes", "roof_shaded": "none", "roof_age_years": 9})
    assert r["ok"] and r["still_missing_to_book"] == []

    r = await run_tool(session, "check_availability", {})
    assert r["ok"] and len(r["slots"]) >= 2

    r = await run_tool(session, "book_appointment", {"slot_id": 1})
    assert r["ok"] and session.facts["appointment"]["id"].startswith("mock-")

    r = await run_tool(session, "end_call", {"disposition": "qualified"})
    assert session.disposition == "qualified"

    finished = events("tool_finished")
    assert [e.data["tool"] for e in finished] == [
        "verify_address", "estimate_savings", "record_answers", "check_availability", "book_appointment", "end_call"]
    assert all("ms" in e.data for e in finished)


async def test_out_of_area_address(session):
    r = await run_tool(session, "verify_address", {"address": "1 Main St, Columbus, Ohio"})
    assert r["ok"] and r["in_service_area"] is False


async def test_unknown_address(session):
    r = await run_tool(session, "verify_address", {"address": "nowhere"})
    assert r == {"ok": False, "error": "address not found", "hint": "ask them to repeat the street and city"}


async def test_estimate_needs_a_verified_address(session):
    r = await run_tool(session, "estimate_savings", {"monthly_bill_usd": 150})
    assert r == {"ok": False, "error": "verify the address first"}
    assert session.facts["monthly_bill_usd"] == 150


async def test_estimate_says_where_its_numbers_come_from(session):
    await run_tool(session, "verify_address", {"address": "Phoenix, Arizona"})
    r = await run_tool(session, "estimate_savings", {"monthly_bill_usd": 150})
    assert r["source"] == "mock" and "assumption" in r["rate_source"] and "before system cost" in r["caveat"]
    assert "25" not in " ".join(r) and "lifetime" not in " ".join(r)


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


async def test_end_call_with_dnc_request_alone_blocks_the_next_call(session, lead, settings):
    await run_tool(session, "end_call", {"disposition": "dnc_request"})
    assert lead.phone in db.dnc_phones() and session.disposition == "dnc_request"
    result = evaluate_lead(lead, settings, now=session.clock(), mode="phone", crm_status=None)
    assert not result.allowed and "dnc" in " ".join(c.name for c in result.checks if not c.passed)


async def test_spoken_opt_out_is_enough_without_any_tool(session, lead):
    await session.add_transcript("agent", "How old is your roof?")
    await session.add_transcript("lead", "please stop calling me")
    assert lead.phone in db.dnc_phones() and session.disposition == "dnc_request"
    with db.session_scope() as s:
        kinds = list(s.exec(select(AuditEntry.kind).where(AuditEntry.call_id == "call1")))
    assert "opt_out_detected" in kinds


# ------------------------------------------------------------------- booking


class SlowCalendar(MockCalendar):
    """Logs every provider call. `delay` holds a booking open; `error` is raised instead of booking."""

    def __init__(self):
        super().__init__()
        self.log, self.delay, self.error, self.cancel_error = [], 0.0, None, None

    async def book(self, start, name, email, tz):
        self.log.append("book")
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return await super().book(start, name, email, tz)

    async def cancel(self, booking_id):
        self.log.append("cancel")
        if self.cancel_error:
            raise self.cancel_error
        await super().cancel(booking_id)


@pytest.fixture
async def calendar(session):
    """A lead who meets every condition, with slots offered."""
    session.integrations.calendar = calendar = SlowCalendar()
    await run_tool(session, "verify_address", {"address": "4410 N 7th St, Phoenix, Arizona"})
    await run_tool(session, "estimate_savings", {"monthly_bill_usd": 220})
    await run_tool(session, "record_answers", {"homeowner": "yes", "roof_shaded": "partly"})
    await run_tool(session, "check_availability", {})
    return calendar


def book(session, slot):
    return run_tool(session, "book_appointment", {"slot_id": slot})


@pytest.mark.parametrize("missing, change", [
    ("homeowner", lambda f: f["answers"].pop("homeowner")),
    ("homeowner", lambda f: f["answers"].update(homeowner="no")),
    ("homeowner", lambda f: f["answers"].update(homeowner="unknown")),
    ("verified_address", lambda f: f.pop("address")),
    ("in_service_area", lambda f: f["address"].update(in_service_area=False)),
    ("minimum_bill", lambda f: f.pop("monthly_bill_usd")),
    ("minimum_bill", lambda f: f.update(monthly_bill_usd=74)),
    ("roof_not_heavily_shaded", lambda f: f["answers"].pop("roof_shaded")),
    ("roof_not_heavily_shaded", lambda f: f["answers"].update(roof_shaded="heavily")),
])
async def test_booking_names_what_is_missing(session, calendar, missing, change):
    change(session.facts)
    r = await book(session, 0)
    assert r["ok"] is False and missing in r["missing"]
    assert calendar.log == [] and "appointment" not in session.facts


async def test_same_slot_twice_is_one_booking(session, calendar):
    first, second = await book(session, 0), await book(session, 0)
    assert first["ok"] and second["booking_id"] == first["booking_id"] and calendar.log == ["book"]


async def test_changing_the_slot_leaves_one_booking(session, calendar):
    first, second = await book(session, 0), await book(session, 1)
    assert calendar.log == ["book", "book", "cancel"]
    assert [b.id for b in calendar.booked.values()] == [second["booking_id"]] != [first["booking_id"]]
    assert session.facts["appointment"]["id"] == second["booking_id"]


async def test_old_booking_that_cannot_be_cancelled_is_reported(session, calendar):
    first = await book(session, 0)
    calendar.cancel_error = IntegrationError("calcom", "HTTP 500")
    assert (await book(session, 1))["ok"]
    assert session.facts["stale_booking"]["id"] == first["booking_id"] and events("stale_booking")
    assert (await book(session, 2))["ok"] is False and calendar.log == ["book", "book", "cancel"]


async def test_barge_in_does_not_lose_a_booking(session, calendar):
    calendar.delay = 0.05
    handler = asyncio.create_task(book(session, 0))
    await asyncio.sleep(0.01)
    handler.cancel()
    with pytest.raises(asyncio.CancelledError):
        await handler
    again = await book(session, 0)  # joins the one still running
    assert again["ok"] and session.facts["appointment"]["id"] == again["booking_id"] and calendar.log == ["book"]
    assert (await book(session, 0))["booking_id"] == again["booking_id"] and calendar.log == ["book"]


async def test_settle_waits_for_a_booking_when_the_call_drops(session, calendar):
    calendar.delay = 0.05
    handler = asyncio.create_task(book(session, 0))
    await asyncio.sleep(0.01)
    handler.cancel()
    await session.settle()
    assert session.facts["appointment"]["id"] and db.get_call("call1").facts["appointment"]


@pytest.mark.parametrize("error", [TimeoutError(), httpx.ReadTimeout("slow"), BookingInDoubt("calcom", "ReadTimeout")])
async def test_timeout_leaves_the_booking_in_doubt(session, calendar, error):
    calendar.error = error
    assert (await book(session, 0))["ok"] is False
    assert session.facts["booking_in_doubt"]["start_utc"] and "appointment" not in session.facts
    assert (await book(session, 0))["ok"] is False and calendar.log == ["book"]


async def test_a_crash_while_booking_leaves_a_note_for_sales(session, calendar):
    """What is on disk at the moment of each provider request must say what to check."""
    seen = []
    real_book, real_cancel = calendar.book, calendar.cancel

    async def book_(*args):
        seen.append(dict(db.get_call("call1").facts))
        return await real_book(*args)

    async def cancel(booking_id):
        seen.append(dict(db.get_call("call1").facts))
        await real_cancel(booking_id)

    calendar.book, calendar.cancel = book_, cancel
    first = (await book(session, 0))["booking_id"]
    second = (await book(session, 1))["booking_id"]
    assert "booking_in_doubt" in seen[0] and "appointment" not in seen[0]
    assert "booking_in_doubt" in seen[1] and seen[1]["appointment"]["id"] == first
    assert seen[2]["stale_booking"]["id"] == first and seen[2]["appointment"]["id"] == second
    facts = db.get_call("call1").facts
    assert facts["appointment"]["id"] == second and not {"booking_in_doubt", "stale_booking"} & facts.keys()


async def test_a_refused_booking_is_not_in_doubt(session, calendar):
    calendar.error = IntegrationError("calendar", "HTTP 409")
    assert (await book(session, 0))["ok"] is False
    assert "booking_in_doubt" not in session.facts and "booking_in_doubt" not in db.get_call("call1").facts


async def test_a_tool_that_ends_after_the_call_does_not_change_the_row(session):
    db.update_call("call1", status=db.CallStatus.PROCESSING, facts={"kept": True})
    session.facts["late"] = True
    session.persist()
    assert db.get_call("call1").facts == {"kept": True}


async def test_no_provider_is_called_after_an_opt_out(session, calendar):
    session.mode, session.twilio_sid, session.settings.transfer_number = "phone", "CA1", CLOSER
    session.integrations.telephony = telephony = RecordingMockTelephony()
    await run_tool(session, "add_to_dnc", {})
    assert (await book(session, 0))["ok"] is False
    assert (await run_tool(session, "transfer_to_human", {"reason": "x"}))["ok"] is False
    assert calendar.log == [] and telephony.calls == []


@respx.mock
async def test_calcom_timeout_is_sent_once_and_in_doubt(session):
    route = respx.post("https://api.cal.com/v2/bookings").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(BookingInDoubt):
        await CalComCalendar("k", 1).book(session.clock(), "A", "a@example.com", "America/Phoenix")
    assert route.call_count == 1


@respx.mock
@pytest.mark.parametrize("status, in_doubt", [(400, False), (409, False), (500, True), (502, True)])
async def test_calcom_refusal_is_not_in_doubt(session, status, in_doubt):
    respx.post("https://api.cal.com/v2/bookings").mock(return_value=httpx.Response(status))
    with pytest.raises(IntegrationError) as e:
        await CalComCalendar("k", 1).book(session.clock(), "A", "a@example.com", "America/Phoenix")
    assert isinstance(e.value, BookingInDoubt) is in_doubt


@respx.mock
async def test_calcom_cancel_request():
    route = respx.post("https://api.cal.com/v2/bookings/uid1/cancel").mock(return_value=httpx.Response(200, json={}))
    await CalComCalendar("k", 1).cancel("uid1")
    request = route.calls.last.request
    assert request.headers["cal-api-version"] and "cancellationReason" in json.loads(request.content)


# ------------------------------------------------------- transfer and ending


@pytest.fixture
def phone(session):
    session.mode, session.twilio_sid, session.settings.transfer_number = "phone", "CA1", CLOSER
    session.integrations.telephony = RecordingMockTelephony()
    return session.integrations.telephony


async def call_handler(session, name, arguments):
    """Runs a tool as the pipeline does; returns the results and why the call was ended, if it was."""
    ended, results = [], []

    async def end_call(reason):
        ended.append(reason)

    class Params:
        async def result_callback(self, result, properties=None):
            results.append(result)

    session.end_call, Params.arguments = end_call, arguments
    await next(t for t in build_tools(session) if t.name == name).handler(Params())
    return results[0], ended


async def test_phone_transfer_waits_for_the_closer(session, phone):
    r, ended = await call_handler(session, "transfer_to_human", {"reason": "wants a person"})
    assert r["ok"] and ended == ["transfer_to_human"]
    assert phone.ops("transfer") == [{"op": "transfer", "call_sid": "CA1", "number": CLOSER, "call_id": "call1"}]
    assert session.facts["transfer"]["status"] == "dialing" and session.disposition == ""
    assert db.get_call("call1").facts["transfer"]["reason"] == "wants a person"


@pytest.mark.parametrize("break_it", [
    lambda s, phone: setattr(phone, "fail_with", IntegrationError("twilio", "HTTP 500")),
    lambda s, phone: setattr(s.settings, "transfer_number", ""),
    lambda s, phone: setattr(s.settings, "transfer_number", "602 555 0100"),
    lambda s, phone: setattr(s.settings, "transfer_number", "+16025550142 ext 5"),
    lambda s, phone: setattr(s.settings, "transfer_number", "+160255501429999"),
], ids=["provider error", "no number", "number not E.164", "extension", "too long"])
async def test_failed_transfer_keeps_the_call_going(session, phone, break_it):
    break_it(session, phone)
    r, ended = await call_handler(session, "transfer_to_human", {"reason": "x"})
    assert r["ok"] is False and ended == [] and session.disposition != "transferred"
    await run_tool(session, "end_call", {"disposition": "transferred"})
    assert session.disposition == "callback"  # the model may not claim a transfer either
    await run_tool(session, "end_call", {"disposition": "callback"})
    assert session.disposition == "callback"


async def test_callback_time_is_checked(session, frozen_clock):
    session.clock = frozen_clock  # 10:00 on 7 December in Phoenix
    for bad in ("tomorrow", "2026-12-07T09:00", "2029-01-01T10:00"):
        r = await run_tool(session, "end_call", {"disposition": "callback", "callback_local": bad})
        assert r["ok"] is False and session.disposition == ""
    r = await run_tool(session, "end_call", {"disposition": "callback", "callback_local": "2026-12-08T14:30"})
    assert r["ok"] and session.disposition == "callback"
    assert session.facts["callback"]["utc"] == "2026-12-08T21:30:00+00:00"


async def test_a_renter_cannot_be_marked_qualified(session):
    await run_tool(session, "record_answers", {"homeowner": "no"})
    await run_tool(session, "end_call", {"disposition": "qualified"})
    assert session.disposition == "not_qualified"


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
