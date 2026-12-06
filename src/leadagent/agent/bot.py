"""The real-time voice pipeline for one call.

    transport.in -> Deepgram STT -> user ctx -> Claude (tools) -> Cartesia TTS
                 -> transport.out -> recorder -> assistant ctx

Silero VAD drives turn-taking and barge-in (the lead can interrupt Ava).
The recorder writes a stereo WAV: left = lead, right = agent.
"""

from __future__ import annotations

import io
import time
import wave
from pathlib import Path

from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import EndWorkerFrame, LLMRunFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.audio.audio_buffer_processor import AudioBufferProcessor
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.transports.base_transport import BaseTransport
from pipecat.workers.runner import WorkerRunner

from leadagent.agent.prompt import build_system_prompt
from leadagent.agent.session import CallSession
from leadagent.agent.tools import build_tools


def write_wav(path: Path, audio: bytes, sample_rate: int, channels: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setsampwidth(2)
        wf.setnchannels(channels)
        wf.setframerate(sample_rate)
        wf.writeframes(audio)
    path.write_bytes(buf.getvalue())


async def run_call(transport: BaseTransport, session: CallSession, *, telephony: bool) -> Path | None:
    """Run the conversation until hang-up. Returns the recording path, if any audio."""
    s = session.settings
    recording_path = s.recordings_dir / f"{session.call_id}.wav"
    saved: list[Path] = []

    stt = DeepgramSTTService(
        api_key=s.deepgram_api_key,
        settings=DeepgramSTTService.Settings(
            model="nova-3", language="en-US", smart_format=True, keyterm=["SunPeak", "solar"]
        ),
    )
    llm = AnthropicLLMService(
        api_key=s.anthropic_api_key,
        settings=AnthropicLLMService.Settings(
            model=s.anthropic_call_model,
            system_instruction=build_system_prompt(session),
            max_tokens=300,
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
    recorder = AudioBufferProcessor(num_channels=2, auto_start_recording=True)

    pipeline = Pipeline(
        [transport.input(), stt, user_agg, llm, tts, transport.output(), recorder, assistant_agg]
    )
    rate = 8000 if telephony else 16000
    worker = PipelineWorker(
        pipeline,
        # Interruptions (barge-in) are on by default in Pipecat 1.x.
        params=PipelineParams(audio_in_sample_rate=rate, audio_out_sample_rate=rate, enable_metrics=True),
    )
    runner = WorkerRunner(handle_sigint=False)

    # --- hang-up hook used by tools and the dashboard -----------------------
    async def end_call(reason: str = "agent") -> None:
        await session.emit("call_ending", reason=reason)
        # Downstream so queued speech (the goodbye) is flushed before ending.
        await llm.push_frame(EndWorkerFrame(), FrameDirection.DOWNSTREAM)

    session.end_call = end_call

    # --- transcript + latency events -----------------------------------------
    turn_timer: dict[str, float] = {}

    @user_agg.event_handler("on_user_turn_stopped")
    async def _on_user_turn(aggregator, strategy, message):
        turn_timer["user_stopped"] = time.perf_counter()
        await session.add_transcript("lead", message.content or "")

    @assistant_agg.event_handler("on_assistant_turn_started")
    async def _on_assistant_started(aggregator, *args):
        started = turn_timer.pop("user_stopped", None)
        if started is not None:
            await session.emit("latency", voice_to_voice_ms=round((time.perf_counter() - started) * 1000))

    @assistant_agg.event_handler("on_assistant_turn_stopped")
    async def _on_assistant_turn(aggregator, message):
        await session.add_transcript("agent", message.content or "", interrupted=bool(message.interrupted))

    # --- recording --------------------------------------------------------------
    @recorder.event_handler("on_audio_data")
    async def _on_audio(buffer, audio, sample_rate, num_channels):
        if audio:
            write_wav(recording_path, audio, sample_rate, num_channels)
            saved.append(recording_path)
            await session.emit("recording_saved", path=str(recording_path),
                               seconds=round(len(audio) / (2 * num_channels * sample_rate), 1))

    # --- connection lifecycle ---------------------------------------------------
    @transport.event_handler("on_client_connected")
    async def _on_connected(transport, client):
        await session.emit("call_connected", mode=session.mode)
        context.add_message({"role": "developer", "content": "The lead just answered. Give your opening line."})
        await worker.queue_frames([LLMRunFrame()])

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
    return saved[-1] if saved else None
