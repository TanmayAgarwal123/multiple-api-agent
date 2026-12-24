"""The summary may describe the call, but what the tools recorded always wins."""

import json
from functools import partial

import anthropic
import httpx2
import pytest

from leadagent.agent.session import CallSession
from leadagent.simulate import run_dry_run
from leadagent.summarize import ModelSummary, summarize

TRANSCRIPT = [{"role": "agent", "text": "Hi"}, {"role": "lead", "text": "I rent."}]
QUALIFIED = {
    "answers": {"homeowner": "yes", "roof_shaded": "none"}, "monthly_bill_usd": 200.0,
    "address": {"state": "AZ", "in_service_area": True},
}
APPOINTMENT = {"id": "b1", "start_utc": "2026-12-08T17:00:00+00:00", "spoken": "Tuesday, December 8 at 10:00 AM"}


@pytest.fixture
def requests():
    return []


@pytest.fixture
def claude(settings, monkeypatch, requests):
    """Makes the model answer with the given fields. The real SDK builds the request."""
    settings.anthropic_api_key, settings.force_mocks = "x", False
    answer = {"summary": "Great call. The site survey is booked for Friday.", "qualified": True, "score": 95,
              "homeowner": "yes", "monthly_bill_usd": 900, "next_action": "Send the crew."}

    def reply(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": settings.anthropic_summary_model,
            "content": [{"type": "text", "text": json.dumps(answer)}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})

    http = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(reply))
    monkeypatch.setattr(anthropic, "AsyncAnthropic", partial(anthropic.AsyncAnthropic, http_client=http))
    return answer


async def test_false_claims_are_corrected(settings, claude):
    s = await summarize(settings, TRANSCRIPT, {}, {"answers": {"homeowner": "no"}}, "not_qualified")
    assert s.source == "claude"
    assert (s.qualified, s.booking, s.homeowner, s.monthly_bill_usd) == (False, "", "no", None)
    assert s.score < 50
    assert "no confirmed site survey booking" in s.summary and "do not qualify" in s.summary


async def test_a_claimed_booking_field_is_overwritten(settings, claude):
    claude.update(summary="All good.", booking="Friday")
    s = await summarize(settings, TRANSCRIPT, {}, QUALIFIED, "qualified")
    assert s.booking == "" and "no confirmed site survey booking" in s.summary
    assert s.qualified and s.score == 79


async def test_true_claims_are_left_alone(settings, claude):
    s = await summarize(settings, TRANSCRIPT, {}, {**QUALIFIED, "appointment": APPOINTMENT}, "qualified")
    assert (s.qualified, s.score, s.booking) == (True, 95, APPOINTMENT["spoken"])
    assert s.summary == claude["summary"]


async def test_dnc_wins_over_everything(settings, claude):
    s = await summarize(settings, TRANSCRIPT, {}, {**QUALIFIED, "appointment": APPOINTMENT}, "dnc_request")
    assert (s.qualified, s.score, s.next_action) == (False, 0, "Do not contact.")


async def test_open_work_is_in_the_next_action(settings, claude):
    facts = {**QUALIFIED, "booking_in_doubt": APPOINTMENT, "stale_booking": {**APPOINTMENT, "id": "old9"},
             "callback": {"local": "2026-12-09T09:00", "tz": "America/Phoenix", "utc": ""}}
    s = await summarize(settings, TRANSCRIPT, {}, facts, "callback")
    assert "not confirmed" in s.next_action and "old9" in s.next_action and "2026-12-09T09:00" in s.next_action


def test_the_model_is_not_asked_for_what_tools_know():
    assert not {"booking", "source"} & set(ModelSummary.model_fields)


async def test_the_request_does_not_force_a_tool(settings, claude, requests):
    """The configured models answer a forced tool_choice with HTTP 400."""
    assert (await summarize(settings, TRANSCRIPT, {}, QUALIFIED, "qualified")).source == "claude"
    (request,) = requests
    assert "tool_choice" not in request and request["output_config"]["format"]["type"] == "json_schema"


async def test_dry_run_books_through_the_real_rules(session: CallSession):
    session.mode, session.settings.dry_run_pace_seconds = "simulated", 0
    await run_dry_run(session)
    assert session.disposition == "qualified" and session.facts["appointment"]
    s = await summarize(session.settings, session.transcript, {}, session.facts, session.disposition)
    assert s.qualified and s.booking == session.facts["appointment"]["spoken"]
