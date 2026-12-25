"""Builds the real Pipecat pipeline with dummy keys (no network) to catch API drift, then runs it with the
speech and model providers replaced by local fakes. Everything between them is the real pipeline."""

import asyncio
import wave

import pytest
from pipecat.audio.dtmf.types import KeypadEntry
from pipecat.frames.frames import (
    InputAudioRawFrame,
    InputDTMFFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import LLMTokenUsage
from pipecat.processors.aggregators.llm_response_universal import LLMUserAggregatorParams
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.tts_service import TTSService
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.turns.user_start import TranscriptionUserTurnStartStrategy
from pipecat.turns.user_stop import SpeechTimeoutUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.workers.runner import WorkerRunner

from leadagent import audit, db
from leadagent.agent import bot
from leadagent.agent.disclosure import GOODBYE, opening_text
from leadagent.agent.tools import run_tool
from leadagent.calls import CallService

RATE = 8000


class DummyWebSocket:
    client_state = None
    application_state = None
    headers: dict = {}

    async def receive_text(self):  # pragma: no cover
        raise RuntimeError("not used")


@pytest.mark.parametrize("model", ["nova-3", "flux-general-en-v1.5"])
async def test_pipeline_builds_and_registers_handlers(session, monkeypatch, model):
    session.settings.deepgram_model = model
    session.settings.anthropic_api_key = "x"
    session.settings.deepgram_api_key = "x"
    session.settings.cartesia_api_key = "x"
    captured = {}

    async def fake_add(self, *workers):
        captured["workers"] = workers

    async def fake_run(self):
        captured["ran"] = True

    monkeypatch.setattr(WorkerRunner, "add_workers", fake_add)
    monkeypatch.setattr(WorkerRunner, "run", fake_run)

    transport = FastAPIWebsocketTransport(
        websocket=DummyWebSocket(), params=FastAPIWebsocketParams(audio_in_enabled=True, audio_out_enabled=True)
    )
    result = await bot.run_call(transport, session, telephony=True)
    assert captured["ran"] and len(captured["workers"]) == 1
    assert result is None  # no audio captured
    assert session.end_call and session.on_opt_out and session.stop_recording


class FakeOutput(BaseOutputTransport):
    played = 0  # samples of speech; Pipecat also writes silence

    async def start(self, frame):
        await super().start(frame)
        await self.set_transport_ready(frame)

    async def write_audio_frame(self, frame):
        await asyncio.sleep(0.005)  # an eighth of real time, so there is time to interrupt
        self.played += frame.audio.count(b"\x01")
        return True


class FakeInput(BaseInputTransport):
    async def start(self, frame):
        await super().start(frame)
        await self.set_transport_ready(frame)


class FakeTransport(BaseTransport):
    def __init__(self):
        super().__init__()
        params = TransportParams(audio_in_enabled=True, audio_out_enabled=True)
        self._in, self._out = FakeInput(params), FakeOutput(params)
        self._register_event_handler("on_client_connected")
        self._register_event_handler("on_client_disconnected")

    def input(self):
        return self._in

    def output(self):
        return self._out


class FakeStt(FrameProcessor):
    def __init__(self, **kwargs):
        super().__init__()

    Settings = dict

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class FakeFlux(DeepgramFluxSTTService):
    """The real Flux client and its turn-taking, minus the network: a test sends the messages Deepgram would."""

    async def _connect(self):
        FakeFlux.live = self

    async def _disconnect(self):
        pass

    def _transport_is_active(self):
        return False

    async def hears(self, event, text=""):
        await self._handle_message({"type": "TurnInfo", "event": event, "transcript": text})


class FakeLlm(FakeStt):
    def can_generate_metrics(self):
        return True

    requests = 0

    async def process_frame(self, frame, direction):
        if not isinstance(frame, LLMContextFrame):
            await super().process_frame(frame, direction)
            return
        await FrameProcessor.process_frame(self, frame, direction)
        FakeLlm.requests += 1
        await self.start_llm_usage_metrics(LLMTokenUsage(prompt_tokens=100, completion_tokens=10, total_tokens=110))
        for out in (LLMFullResponseStartFrame(), LLMTextFrame("Do you own the home?"), LLMFullResponseEndFrame()):
            await self.push_frame(out)


def speech(text):
    return b"\x01\x00" * (RATE * len(text) // 60)


class FakeTts(TTSService):
    def __init__(self):
        super().__init__(push_start_frame=True, push_stop_frames=True, stop_frame_timeout_s=0.05, sample_rate=RATE)

    def can_generate_metrics(self):
        return True

    async def run_tts(self, text, context_id):
        await self.start_tts_usage_metrics(text)
        yield TTSAudioRawFrame(speech(text), RATE, 1, context_id=context_id)


def fake_tts_service(**kwargs):
    return FakeTts()


fake_tts_service.Settings = dict


class LiveCall:
    """One pipeline run, driven the way Twilio and a caller would."""

    def __init__(self, session):
        self.session, self.transport = session, FakeTransport()
        self.task = asyncio.create_task(bot.run_call(self.transport, session, telephony=True))

    async def connect(self):
        await self.until(lambda: self.session.end_call or self.task.done())
        assert not self.task.done(), self.task.exception()
        await asyncio.sleep(0.1)  # StartFrame has to get through first
        await self.transport._call_event_handler("on_client_connected", None)

    async def says(self, text):
        if self.session.settings.deepgram_model != "nova-3":
            await FakeFlux.live.hears("StartOfTurn")
            await FakeFlux.live.hears("Update", text)
            await FakeFlux.live.hears("EndOfTurn", text)
            return
        await self.transport.input().push_frame(TranscriptionFrame(text, "", "", finalized=True))

    async def presses(self, key):
        await self.transport.input().push_frame(InputDTMFFrame(button=key))

    async def talks(self, seconds):
        for _ in range(int(seconds * 50)):
            await self.transport.input().push_frame(InputAudioRawFrame(b"\x02\x00" * (RATE // 50), RATE, 1))
            await asyncio.sleep(0.001)

    async def hangs_up(self):
        await self.transport._call_event_handler("on_client_disconnected", None)
        return await asyncio.wait_for(self.task, 5)

    @staticmethod
    async def until(condition, timeout=8):
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0.01)

    def agent_lines(self):
        return [t["text"] for t in self.session.transcript if t["role"] == "agent"]


def kinds():
    return [e.kind for e in entries()]


def entries(kind=None):
    with db.session_scope() as s:
        rows = s.exec(db.select(audit.AuditEntry).order_by(audit.AuditEntry.seq)).all()
    return [e for e in rows if kind in (None, e.kind)]


def events(kind):
    with db.session_scope() as s:
        return [e.data for e in s.exec(db.select(db.Event).where(db.Event.kind == kind))]


@pytest.fixture(params=["nova-3", "flux-general-en-v1.5"])
async def call(session, monkeypatch, request):
    """Every promise below has to hold with either way of deciding when the caller has finished."""
    session.settings.deepgram_model = request.param
    FakeLlm.requests = 0
    monkeypatch.setattr(bot, "DeepgramSTTService", FakeStt)
    monkeypatch.setattr(bot, "DeepgramFluxSTTService", FakeFlux)
    monkeypatch.setattr(bot, "AnthropicLLMService", FakeLlm)
    monkeypatch.setattr(bot, "CartesiaTTSService", fake_tts_service)

    def params(**kwargs):  # end the lead's turn quickly, without audio for the turn detector
        return LLMUserAggregatorParams(user_turn_strategies=UserTurnStrategies(
            start=[TranscriptionUserTurnStartStrategy()],
            stop=[SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=0.05)],
        ), user_turn_stop_timeout=0.2, **kwargs)

    if request.param == "nova-3":
        monkeypatch.setattr(bot, "LLMUserAggregatorParams", params)
    live = LiveCall(session)
    await live.connect()
    yield live
    if not live.task.done():
        await live.hangs_up()


async def test_disclosure_is_spoken_without_the_model_then_recording_starts(call, session):
    await call.until(lambda: "recording_started" in kinds())
    assert FakeLlm.requests == 0
    assert call.agent_lines() == [opening_text(session.settings, session.lead)]
    [entry] = entries("disclosure_spoken")
    assert '"delivered":true' in entry.data.replace(" ", "")

    await call.talks(6)  # more than one chunk
    await call.says("Sure, go ahead")
    await call.until(lambda: FakeLlm.requests == 1)
    path = await call.hangs_up()
    assert path == session.settings.recordings_dir / "call1.wav"
    with wave.open(str(path)) as wav:
        assert (wav.getnchannels(), wav.getframerate()) == (2, RATE) and wav.getnframes() >= 5 * RATE


async def test_interrupted_twice_goes_on_without_recording(call, session):
    await call.until(lambda: call.transport.output() and FakeLlm.requests == 0)
    await asyncio.sleep(0.2)
    await call.says("Who is this?")
    await call.until(lambda: len(entries("disclosure_spoken")) == 1)
    await asyncio.sleep(0.5)
    assert FakeLlm.requests == 0  # the disclosure is repeated before the model may answer
    await call.says("What do you want?")
    await call.until(lambda: FakeLlm.requests == 1)
    await call.talks(1)
    assert [('"delivered":true' in e.data.replace(" ", "")) for e in entries("disclosure_spoken")] == [False, False]
    assert "recording_started" not in kinds()
    assert await call.hangs_up() is None
    assert not (session.settings.recordings_dir / "call1.wav").exists()


async def test_one_interruption_repeats_the_disclosure_and_then_records(call):
    await asyncio.sleep(0.2)
    await call.says("Hello?")
    await call.until(lambda: "recording_started" in kinds())
    assert FakeLlm.requests == 0
    assert len(entries("disclosure_spoken")) == 2


async def test_opt_out_by_voice_ends_with_the_fixed_goodbye(call, session, lead):
    await call.until(lambda: "recording_started" in kinds())
    await call.says("Please stop calling me")
    await call.until(lambda: session.opted_out)
    assert lead.phone in db.dnc_phones()
    await asyncio.wait_for(call.task, 8)
    assert call.agent_lines()[-1] == GOODBYE
    assert session.disposition == "dnc_request"


@pytest.mark.parametrize("pause", [0, 0.1])
async def test_talking_over_the_goodbye_does_not_cut_it_off(call, session, pause):
    await call.until(lambda: "recording_started" in kinds())
    await call.says("Please stop calling me")
    await call.until(lambda: session.opted_out)
    call.transport.output().played = 0
    await asyncio.sleep(pause)
    await call.says("Wait, what about the price?")
    await asyncio.wait_for(call.task, 8)
    assert FakeLlm.requests == 0
    # Audio, not the transcript: Pipecat closes the transcript turn at the interruption although it plays on.
    assert call.transport.output().played >= 0.9 * len(speech(GOODBYE)) / 2


async def test_key_nine_opts_out_and_ends_the_call(call, session, lead):
    for key in (KeypadEntry.ONE, KeypadEntry.STAR, KeypadEntry.ZERO):
        await call.presses(key)
    await asyncio.sleep(0.1)
    assert not session.opted_out and lead.phone not in db.dnc_phones()
    await call.presses(KeypadEntry.NINE)
    await asyncio.wait_for(call.task, 8)
    assert lead.phone in db.dnc_phones() and session.disposition == "dnc_request"
    assert FakeLlm.requests == 0


async def test_opt_out_ends_the_call_even_if_the_goodbye_never_plays(call, session, monkeypatch):
    async def stuck(self, frame):
        await asyncio.sleep(3600)

    assert bot.HARD_STOP_S < 10
    monkeypatch.setattr(bot, "HARD_STOP_S", 0.3)
    monkeypatch.setattr(FakeOutput, "write_audio_frame", stuck)
    await session.opt_out("transcript", "stop calling")
    await asyncio.wait_for(call.task, 5)


async def test_declining_deletes_the_recording(call, session):
    await call.until(lambda: "recording_started" in kinds())
    path = session.settings.recordings_dir / "call1.wav"
    await call.talks(12)
    await call.until(path.exists)
    r = await run_tool(session, "decline_recording", {})
    assert r["ok"] and not path.exists()
    await call.talks(6)
    result = await call.hangs_up()
    assert result is None and not path.exists()

    db.update_call("call1", status=db.CallStatus.IN_PROGRESS)
    service = CallService(session.settings, session.integrations, session.bus)
    await service.finish(session, result)
    row = db.get_call("call1")
    assert (row.status, row.recording_path) == (db.CallStatus.COMPLETED, "") and not path.exists()


async def test_the_call_logs_its_reply_delay_and_its_cost(call, session):
    await call.until(lambda: "recording_started" in kinds())
    await call.talks(2)
    await asyncio.sleep(0.6)  # sooner than this Pipecat counts the reply as part of the same speech
    lead_audio = call.transport.input()
    flux = session.settings.deepgram_model != "nova-3"
    if flux:
        await FakeFlux.live.hears("StartOfTurn")
        await asyncio.sleep(0.05)
    await lead_audio.push_frame(VADUserStartedSpeakingFrame(start_secs=0.2))
    await lead_audio.push_frame(VADUserStoppedSpeakingFrame(stop_secs=0.2))
    if flux:
        await FakeFlux.live.hears("EndOfTurn", "Sure, go ahead")
    else:  # these tests start the turn at the transcript, after the silence, so only the total is known
        await call.says("Sure, go ahead")
    await call.until(lambda: events("latency"))
    [delay] = events("latency")  # the greeting is not a reply
    assert delay["reply_delay_ms"] >= 200 and bool(delay["parts"]) == flux
    if flux:
        assert delay["parts"]["turn_end"] >= 200
        assert abs(sum(delay["parts"].values()) - delay["reply_delay_ms"]) <= len(delay["parts"])
    await call.hangs_up()

    used = db.get_call("call1").cost["usage"]
    assert used["deepgram"] == {session.settings.deepgram_model: pytest.approx(2, abs=0.05)}
    assert used["twilio"] == {"stream_seconds": pytest.approx(2, abs=0.05)}
    assert [t["input"] for t in used["claude"].values()] == [100]
    assert used["cartesia"]["characters"] >= len(opening_text(session.settings, session.lead))


async def test_declining_before_the_disclosure_ends_prevents_recording(call, session):
    await run_tool(session, "decline_recording", {})
    await call.until(lambda: entries("disclosure_spoken"))
    assert "recording_started" not in kinds()
    await call.talks(1)
    assert await call.hangs_up() is None
