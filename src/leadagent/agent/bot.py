"""The real-time voice pipeline for one call.

    transport.in -> keypad -> Deepgram STT -> user ctx -> gate -> Claude (tools) -> gate -> Cartesia TTS
                 -> transport.out -> recorder -> assistant ctx

Turn-taking and barge-in (the lead can interrupt Ava): Silero VAD and a local turn model with Nova-3; Deepgram
itself with a Flux model (DEEPGRAM_MODEL).
The opening is fixed text. The gates keep the model silent until it has been said, and again after an opt-out.
The recorder starts only once the whole disclosure was played. Stereo WAV: left = lead, right = agent.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from loguru import logger
from pipecat.audio.dtmf.types import KeypadEntry
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import EndWorkerFrame, Frame, InputDTMFFrame, LLMContextFrame, TTSSpeakFrame
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.audio.audio_buffer_processor import AudioBufferProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.stt_service import STTService
from pipecat.transports.base_transport import BaseTransport
from pipecat.workers.runner import WorkerRunner

from leadagent import claude, costs
from leadagent.agent.disclosure import GOODBYE, Disclosure
from leadagent.agent.metrics import UsageObserver, reply_delay
from leadagent.agent.prompt import build_system_prompt
from leadagent.agent.recording import CallRecorder, WavWriter
from leadagent.agent.session import CallSession
from leadagent.agent.tools import build_tools
from leadagent.config import Settings

CHUNK_SECONDS = 5  # audio held in memory between writes; a crash loses at most this much
HARD_STOP_S = 9.0  # after an opt-out the call is over within this time even if the goodbye never plays


class KeypadOptOut(FrameProcessor):
    """Pressing 9 at any time opts out. Other keys do nothing."""

    def __init__(self, on_opt_out: Callable[[], Awaitable[None]]) -> None:
        super().__init__()
        self._on_opt_out = on_opt_out

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InputDTMFFrame):
            if frame.button == KeypadEntry.NINE:
                await self._on_opt_out()
            return
        await self.push_frame(frame, direction)


class ModelGate(FrameProcessor):
    """Stops requests to the model while it may not talk. One sits on each side of it, because tool
    results reach it from downstream."""

    def __init__(self, is_open: Callable[[], bool]) -> None:
        super().__init__()
        self._is_open = is_open

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame) and not self._is_open():
            return
        await self.push_frame(frame, direction)


KEYTERMS = ["SunPeak", "solar"]


def build_stt(s: Settings) -> STTService:
    """Flux recommends its own turn-taking to the rest of the pipeline, which then uses it."""
    if s.deepgram_model.startswith("flux"):
        return DeepgramFluxSTTService(api_key=s.deepgram_api_key, settings=DeepgramFluxSTTService.Settings(
            model=s.deepgram_model, keyterm=KEYTERMS, numerals=True))
    return DeepgramSTTService(api_key=s.deepgram_api_key, settings=DeepgramSTTService.Settings(
        model=s.deepgram_model, language="en-US", smart_format=True, keyterm=KEYTERMS))


async def run_call(transport: BaseTransport, session: CallSession, *, telephony: bool) -> Path | None:
    """Run the conversation until hang-up. Returns the recording path, if any audio."""
    s = session.settings
    rate = 8000 if telephony else 16000
    recording = CallRecorder(session, WavWriter(s.recordings_dir / f"{session.call_id}.wav", rate, channels=2))
    write_order = asyncio.Lock()
    hard_stops: set[asyncio.Task[None]] = set()

    stt = build_stt(s)
    llm = AnthropicLLMService(
        api_key="",  # unused: the client has the key
        client=claude.client(s),
        settings=AnthropicLLMService.Settings(
            model=claude.model_id(s, s.anthropic_call_model),
            system_instruction=build_system_prompt(session),
            max_tokens=1024,  # thinking counts too; the prompt keeps replies short
            enable_prompt_caching=True,
        ),
    )
    tts = CartesiaTTSService(
        api_key=s.cartesia_api_key,
        settings=CartesiaTTSService.Settings(voice=s.cartesia_voice_id),
    )

    context = LLMContext(tools=build_tools(session))
    user_agg, assistant_agg = LLMContextAggregatorPair(
        context, user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer())
    )
    # buffer_size is in bytes of one 16-bit channel.
    recorder = AudioBufferProcessor(num_channels=2, buffer_size=CHUNK_SECONDS * rate * 2)

    def model_may_talk() -> bool:
        return disclosure.done and not session.opted_out

    async def pressed_nine() -> None:
        await session.opt_out("keypad", "9")

    pipeline = Pipeline([
        transport.input(), KeypadOptOut(pressed_nine), stt, user_agg, ModelGate(model_may_talk), llm,
        ModelGate(model_may_talk), tts, transport.output(), recorder, assistant_agg,
    ])
    used, delays = UsageObserver(s.deepgram_model), UserBotLatencyObserver()
    worker = PipelineWorker(
        pipeline,
        # Interruptions (barge-in) are on by default in Pipecat 1.x.
        params=PipelineParams(audio_in_sample_rate=rate, audio_out_sample_rate=rate, enable_metrics=True,
                              enable_usage_metrics=True),
        observers=[used, delays],
    )
    runner = WorkerRunner(handle_sigint=False)

    # --- hang-up hook used by tools and the dashboard -----------------------
    def stop_within(seconds: float) -> None:
        async def stop() -> None:
            await asyncio.sleep(seconds)
            await runner.cancel()

        task = asyncio.create_task(stop())
        hard_stops.add(task)

    async def end_call(reason: str = "agent") -> None:
        await session.emit("call_ending", reason=reason)
        if reason == "voicemail":  # the phone leg is already gone or playing a message
            await runner.cancel()
        elif (session.facts.get("transfer") or {}).get("status") == "dialing":
            # Twilio closes the stream itself as it starts the transfer. Closing it first could end the call.
            stop_within(HARD_STOP_S)
        else:
            # Downstream so queued speech (the goodbye) is flushed before ending.
            await llm.push_frame(EndWorkerFrame(), FrameDirection.DOWNSTREAM)

    async def on_opt_out() -> None:
        """Cut the model off, say one fixed sentence that cannot be interrupted, and hang up."""
        stop_within(HARD_STOP_S)
        await llm.broadcast_interruption()
        goodbye = TTSSpeakFrame(GOODBYE)
        goodbye.interruptible = False
        await llm.push_frame(goodbye)
        await llm.push_frame(EndWorkerFrame(), FrameDirection.DOWNSTREAM)

    # --- disclosure and recording ----------------------------------------------
    async def speak(text: str) -> None:
        await worker.queue_frame(TTSSpeakFrame(text))

    recording.start_capture = recorder.start_recording
    disclosure = Disclosure(recording.opening, speak, recording.disclosure_result)

    async def stop_recording() -> None:
        await recorder.stop_recording()
        await asyncio.to_thread(recording.delete)  # chunks still on their way are ignored from here on

    session.on_opt_out = on_opt_out
    session.stop_recording = stop_recording
    session.end_call = end_call

    # --- transcript + latency events -----------------------------------------
    totals: list[float] = []  # of the reply whose breakdown comes next; a greeting has none

    @delays.event_handler("on_latency_measured")
    async def _on_reply(observer, seconds):
        totals.append(seconds)

    @delays.event_handler("on_latency_breakdown")
    async def _on_reply_parts(observer, breakdown):
        if totals:
            await session.emit("latency", **reply_delay(totals.pop(), breakdown))

    @user_agg.event_handler("on_user_turn_started")
    async def _on_user_started(aggregator, strategy):
        await disclosure.lead_started()

    @user_agg.event_handler("on_user_turn_stopped")
    async def _on_user_turn(aggregator, strategy, message):
        await session.add_transcript("lead", message.content or "")
        if not session.opted_out:
            await disclosure.lead_stopped()

    @assistant_agg.event_handler("on_assistant_turn_stopped")
    async def _on_assistant_turn(aggregator, message):
        await session.add_transcript("agent", message.content or "", interrupted=bool(message.interrupted))
        await disclosure.agent_stopped(message.content or "", bool(message.interrupted))

    @recorder.event_handler("on_audio_data")
    async def _on_audio(buffer, audio, sample_rate, num_channels):
        async with write_order:  # handlers run as separate tasks; the lock serves them in order
            await asyncio.to_thread(recording.append, audio)

    # --- connection lifecycle ---------------------------------------------------
    @transport.event_handler("on_client_connected")
    async def _on_connected(transport, client):
        await session.emit("call_connected", mode=session.mode)
        await disclosure.start()

    @transport.event_handler("on_client_disconnected")
    async def _on_disconnected(transport, client):
        await session.emit("call_disconnected")
        await recorder.stop_recording()
        await runner.cancel()

    await runner.add_workers(worker)
    try:
        await runner.run()
    except Exception:
        logger.exception(f"[{session.call_id}] pipeline crashed")
        await session.emit("pipeline_error")
    finally:
        for task in hard_stops:
            task.cancel()
        await session.settle()
        costs.add(session.call_id, used.usage(telephony=telephony))
        path = await asyncio.to_thread(recording.finish)
    if path is not None:
        await session.emit("recording_saved", path=str(path), seconds=round(recording.writer.seconds, 1))
    return path
