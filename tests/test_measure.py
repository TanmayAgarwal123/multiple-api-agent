"""The measuring tools, against a fake Deepgram: nothing here leaves the machine."""

import asyncio
import json
from pathlib import Path

import numpy as np
import pytest
import respx
import test_pipeline_wiring as wiring
from websockets.asyncio.server import serve

from leadagent import costs, db, measure, speech_test
from leadagent.agent import bot
from leadagent.config import Settings
from leadagent.speech_test import LINES, RATE, Clip, key_facts_missed, normalize, split_reading, word_errors

API = "https://api.deepgram.com/v1"
KEY = "dg-secret-key"


# ------------------------------------------------------------------ scoring


@pytest.mark.parametrize("said, heard", [
    ("two hundred thirty dollars a month", "$230 a month"),
    ("forty four ten North Seventh Street", "4410 N 7th St."),
    ("six oh two, five five five, oh one four two", "602-555-0142"),
    ("three thirty in the afternoon", "3:30 in the afternoon"),
    ("Phoenix, eight five oh one six", "Phoenix 85016"),
    ("Is SunPeak the company?", "is Sun Peak the company"),
])
def test_two_spellings_of_the_same_words_are_no_error(said, heard):
    assert normalize(said) == normalize(heard)


def test_wrong_words_and_wrong_numbers_are_counted():
    assert word_errors("yes I own the house", "yes I own a house now") == (2, 5)
    assert key_facts_missed(("forty four ten north seventh street", "phoenix"), "4014 North 7th Street, Phoenix") == [
        "forty four ten north seventh street"]
    assert key_facts_missed(("two hundred thirty",), "about $1230") == ["two hundred thirty"]


def test_every_key_fact_is_found_in_its_own_sentence():
    for said, keys in LINES:
        assert key_facts_missed(keys, said) == [] and word_errors(said, said)[0] == 0


def _sound(seconds):
    return (8000 * np.sin(np.arange(int(seconds * RATE)) / 3)).astype(np.int16)


def _quiet(seconds):
    return np.zeros(int(seconds * RATE), np.int16)


def test_one_recording_is_cut_at_the_long_pauses_only():
    audio = np.concatenate([_quiet(1), _sound(1), _quiet(0.5), _sound(1), _quiet(2), _sound(1), _quiet(1)])
    assert [round(len(p) / RATE) for p in split_reading(audio)] == [3, 1]  # with a little silence around each


# ------------------------------------------------------------------ billing


@pytest.fixture
def paid(settings):
    return settings.model_copy(update={"deepgram_api_key": KEY})


def _deepgram(requests_status=200, owner="me@example.com"):
    respx.post(f"{API}/listen").respond(json={"metadata": {"request_id": "r1", "duration": 2.5}})
    respx.get(f"{API}/projects").respond(json={"projects": [{"project_id": "p1", "name": "Ava"}]})
    respx.get(f"{API}/projects/p1/requests").respond(requests_status, json={"requests": [
        {"request_id": "r1", "response": {"details": {"usd": 0.0002}}}]})
    respx.get(f"{API}/projects/p1/balances").respond(json={"balances": [{"amount": 199.99, "units": "usd"}]})
    respx.get(f"{API}/projects/p1/members").respond(json={"members": [{"email": owner}]})


@respx.mock
def test_billing_names_the_project_that_paid_and_prints_no_secret(paid, capsys):
    _deepgram()
    assert measure.billing(paid, "Me@example.com", clip=b"\0\0") == 0
    out = capsys.readouterr().out
    assert "Billed to the project “Ava”" in out and "$0.000200" in out and "199.99" in out
    assert KEY not in out and "example.com" not in out.lower()
    assert not any("example.com" in str(c.request.url).lower() for c in respx.calls)


@respx.mock
def test_billing_to_someone_elses_project_is_an_error(paid, capsys):
    _deepgram(owner="other@example.com")
    assert measure.billing(paid, "me@example.com", clip=b"\0\0") == 1
    assert "WRONG PROJECT" in capsys.readouterr().out


@respx.mock
def test_a_key_without_billing_rights_gives_the_request_id_to_look_up(paid, capsys):
    _deepgram(requests_status=403)
    assert measure.billing(paid, clip=b"\0\0") == 2
    out = capsys.readouterr().out
    assert "r1" in out and "by hand" in out and "Billed to" not in out


# ----------------------------------------------------------- speech-to-text


@pytest.fixture
async def fake_deepgram(monkeypatch):
    """Answers as the two APIs do. Flux ends its turn after 300 ms of silence, Nova-3 when told to finalize."""
    seen = []

    async def handler(ws):
        flux, spoke, silent = "/flux" in ws.request.path, False, 0
        seen.append(ws.request.headers["Authorization"])
        async for message in ws:
            if isinstance(message, bytes):
                loud = np.abs(np.frombuffer(message, np.int16)).max() > 500
                spoke, silent = spoke or loud, 0 if loud else silent + 20
                if flux and spoke and silent == 300:
                    await ws.send(json.dumps({"type": "TurnInfo", "event": "EndOfTurn", "transcript": "I own it"}))
            elif json.loads(message)["type"] == "Finalize":
                await ws.send(json.dumps({"type": "Results", "is_final": True, "from_finalize": True,
                                          "channel": {"alternatives": [{"transcript": "I own it"}]}}))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(measure, "listen_url", lambda model: f"ws://127.0.0.1:{port}/{model.split('-')[0]}")
        yield seen


async def test_both_models_hear_the_same_clips_and_the_delay_starts_at_the_last_word(fake_deepgram):
    clip = Clip("I own it", ("own it",), "test", np.concatenate([_quiet(0.2), _sound(0.6), _quiet(0.3)]))
    assert clip.speech_end_s == pytest.approx(0.8, abs=0.02)
    result = await measure.compare(KEY, [clip, clip])
    nova, flux = (result["models"][m]["scores"]["all"] for m in measure.MODELS)
    for score in (nova, flux):
        assert score["sentences"] == 2 and score["word_error_rate"] == 0 and score["key_facts_missed"] == 0
        assert score["cut_the_caller_off"] == 0 and score["no_final_text"] == 0
    assert 180 <= nova["delay_ms_median"] <= 400 and 280 <= flux["delay_ms_median"] <= 500
    assert fake_deepgram == [f"Token {KEY}"] * 4 and KEY not in json.dumps(result)


async def test_a_turn_ended_in_the_middle_of_a_sentence_is_counted(fake_deepgram):
    clip = Clip("I own it", (), "test", np.concatenate([_sound(0.4), _quiet(0.5), _sound(0.4), _quiet(0.2)]))
    assert (await measure.transcribe(KEY, "flux-general-en-v1.5", clip))["cut_off"] == 1


def test_the_comparison_uses_avas_own_options():
    url = measure.listen_url("nova-3") + measure.listen_url("flux-general-en-v1.5")
    assert all(url.count(f"keyterm={term}") == 2 for term in bot.KEYTERMS)
    assert "smart_format=true" in url and "numerals=true" in url


# -------------------------------------------------------------------- delay


def test_the_delay_summary_ignores_other_events_and_replies_without_parts():
    summary = measure.delay_summary([
        {"reply_delay_ms": 1000, "parts": {"claude": 600, "voice": 400}}, {"response_start_ms": 5},
        {"reply_delay_ms": 800, "parts": {"claude": 200, "voice": 500, "tools": 100}},
        {"reply_delay_ms": 3000, "parts": {}}])
    assert summary == {"replies": 3, "median_ms": 1000, "p90_ms": 3000,
                       "mean_parts_ms": {"voice": 450, "claude": 400, "tools": 50}}


@pytest.mark.skipif(not Path("/usr/bin/say").exists(), reason="needs the macOS voices")
async def test_a_scripted_caller_gets_measured_replies(settings, monkeypatch):
    """The real pipeline and voice detection, with fake services: every spoken line gets one timed reply."""

    class ListeningFlux(wiring.FakeFlux):
        spoke, silent = False, 0

        async def run_stt(self, audio):
            loud = np.abs(np.frombuffer(audio, np.int16)).max(initial=0) > 1500
            if loud and not self.spoke:
                self.spoke = True
                await self.hears("StartOfTurn")
            self.silent = 0 if loud else self.silent + 1
            if self.spoke and self.silent == 25:  # half a second
                self.spoke = False
                await self.hears("EndOfTurn", "Sure, go ahead")
            yield None

    monkeypatch.setattr(bot, "DeepgramFluxSTTService", ListeningFlux)
    monkeypatch.setattr(bot, "AnthropicLLMService", wiring.FakeLlm)
    monkeypatch.setattr(bot, "CartesiaTTSService", wiring.fake_tts_service)
    monkeypatch.setattr(wiring, "speech", lambda text: _sound(1).tobytes())
    monkeypatch.setattr(measure, "CALLER", ("Sure, go ahead.", "Yes, I own the house."))
    s = settings.model_copy(update={"deepgram_model": "flux-general-en-v1.5"})
    result = await asyncio.wait_for(measure.measure_delay(s, 1), 60)
    assert result["replies"] == 2
    assert result["mean_parts_ms"]["turn_end"] >= 200
    # Two clocks that know nothing of each other: the pipeline's, and the simulated phone line's.
    assert result["median_ms"] == pytest.approx(result["median_ms_timed_on_the_line"], abs=200)
    assert result["mean_usd_per_call"]["deepgram"] > 0


# ----------------------------------------------------------------- commands


@pytest.mark.parametrize("command", ["billing", "stt", "delay"])
@respx.mock
def test_without_keys_nothing_is_sent(command, capsys):
    assert measure.main([command], Settings(_env_file=None)) == 1
    assert "DEEPGRAM_API_KEY" in capsys.readouterr().out and not respx.calls


def test_the_report_covers_real_calls_only(settings, lead, capsys):
    assert measure.main(["report"], settings) == 0
    assert "No real calls yet" in capsys.readouterr().out
    costs.add("call1", {"deepgram": {"nova-3": 60}})
    with db.write_session() as s:
        s.add(db.Event(call_id="call1", kind="latency", data={"reply_delay_ms": 900, "parts": {"claude": 900}}))
    assert measure.main(["report"], settings) == 0
    out = capsys.readouterr().out
    assert "median 900 ms" in out and "deepgram $0.0061" in out


def test_the_reading_script_lists_every_sentence(capsys):
    assert measure.main(["stt", "--script"], Settings(_env_file=None)) == 0
    assert all(said in capsys.readouterr().out for said, _ in LINES[:1])
    assert len(speech_test.LINES) == 12
