"""The cost log: usage times list price, per service, stored on the call. And how a reply's delay is split."""

import pytest
from pipecat.observers.user_bot_latency_observer import LatencyBreakdown, LatencyContribution, MeasuredFrom

from leadagent import costs, db
from leadagent.agent.metrics import reply_delay
from leadagent.calls import CallService


def test_each_service_is_priced_from_its_usage():
    usd, unknown = costs.price({
        "deepgram": {"nova-3": 120},
        "claude": {"claude-haiku-5-5": {"input": 1000, "cache_write": 2000, "cache_read": 10_000, "output": 400}},
        "cartesia": {"characters": 1000},
        "twilio": {"call_seconds": 121, "stream_seconds": 118, "machine_detections": 1},
    })
    assert unknown == []
    assert usd == {
        "deepgram": pytest.approx(2 * (0.0048 + 0.0013)),
        "claude": pytest.approx((1000 * 0.10 + 2000 * 0.125 + 10_000 * 0.01 + 400 * 0.50) / 1e6),
        "cartesia": pytest.approx(0.05),
        "twilio": pytest.approx(3 * 0.0140 + 2 * 0.0044 + 0.0075),
    }


def test_a_flux_version_uses_the_flux_price_and_an_unknown_model_is_reported():
    usd, unknown = costs.price({"deepgram": {"flux-general-en-v1.5": 60, "nova-9": 60},
                                "claude": {"claude-next": {"input": 5}}})
    assert usd == {"deepgram": 0.0065} and unknown == ["nova-9", "claude-next"]


def test_the_models_the_app_uses_have_prices(settings):
    for model in (settings.anthropic_call_model, settings.anthropic_summary_model):
        assert model in costs.CLAUDE_PER_MTOK
    assert costs.price({"deepgram": {settings.deepgram_model: 1}})[1] == []


def test_usage_adds_up_on_the_call_and_a_repeated_report_counts_once(lead):
    costs.add("call1", {"deepgram": {"nova-3": 30}})
    costs.add("call1", {"deepgram": {"nova-3": 30}, "twilio": {"stream_seconds": 60}})
    for _ in range(2):
        costs.add("call1", {"twilio": {"call_seconds": 60, "machine_detections": 1}}, once="twilio")
    cost = db.get_call("call1").cost
    assert cost["usage"] == {"deepgram": {"nova-3": 60},
                             "twilio": {"stream_seconds": 60, "call_seconds": 60, "machine_detections": 1}}
    assert cost["total_usd"] == pytest.approx(0.0061 + 0.0140 + 0.0044 + 0.0075)


def test_nothing_used_stores_nothing_and_an_unknown_call_is_not_an_error(lead):
    assert costs.add("call1", {}) is None and costs.add("missing", {"cartesia": {"characters": 1}}) is None
    assert db.get_call("call1").cost is None


async def test_twilio_minutes_come_from_its_status_callback(session, telephony):
    session.integrations.telephony = telephony
    service = CallService(session.settings, session.integrations, session.bus)
    db.update_call("call1", status=db.CallStatus.COMPLETED)
    for status, duration in (("ringing", ""), ("completed", "95"), ("completed", "95")):
        await service.twilio_status("call1", status, duration)
    assert db.get_call("call1").cost["usage"]["twilio"] == {"call_seconds": 95, "machine_detections": 1}


def test_a_mock_call_costs_nothing(auth_client, lead):
    state = auth_client.app.state.s
    state.settings.dry_run_pace_seconds = 0
    with db.session_scope() as s:  # the fixture's own call would count as already in progress
        s.delete(s.get_one(db.Call, "call1"))
        s.commit()
    call_id = auth_client.post("/api/calls", json={"lead_id": lead.id, "mode": "simulated"}).json()["call_id"]
    for _ in range(200):
        call = auth_client.get(f"/api/calls/{call_id}").json()
        if call["status"] == "completed":
            break
    assert call["status"] == "completed" and call["cost"] is None


def _part(key, seconds):
    return LatencyContribution(key=key, label=key, owner="x", owner_kind="service", start_time=0, duration_secs=seconds)


def test_reply_delay_is_split_by_cause_and_adds_up():
    parts = [_part("endpointing_wait", 0.2), _part("transcription", 0.1), _part("turn_detection", 0.05),
             _part("llm_inference", 0.4), _part("sentence_aggregation", 0.1), _part("speech_synthesis", 0.15),
             _part("pipeline", 0.01)]
    measured = LatencyBreakdown(contributions=parts, measured_from=MeasuredFrom.USER_SILENCE)
    assert reply_delay(1.01, measured) == {"reply_delay_ms": 1010, "parts": {
        "turn_end": 250, "stt": 100, "claude": 400, "first_sentence": 100, "voice": 150, "other": 10}}
    lost = LatencyBreakdown(contributions=parts, measured_from=MeasuredFrom.CLIENT_CONNECTED)
    assert reply_delay(0.9, lost) == {"reply_delay_ms": 900, "parts": {}}
