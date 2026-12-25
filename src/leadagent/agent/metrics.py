"""Measures one call: how long the caller waits for each reply, and what each service was used for."""

from __future__ import annotations

from typing import Any

from pipecat.frames.frames import InputAudioRawFrame, MetricsFrame
from pipecat.metrics.metrics import LLMUsageMetricsData, TTSUsageMetricsData
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.observers.user_bot_latency_observer import LatencyBreakdown, MeasuredFrom

# Pipecat's names for the stretches between the caller's last sound and Ava's first one.
PARTS = {
    "endpointing_wait": "turn_end",  # waiting to be sure the caller has finished
    "turn_detection": "turn_end",
    "transcription": "stt",
    "llm_inference": "claude",
    "llm_tool_call": "claude",
    "function_handler": "tools",
    "sentence_aggregation": "first_sentence",  # Claude is still writing the first sentence
    "speech_synthesis": "voice",
}


def reply_delay(total_secs: float, breakdown: LatencyBreakdown) -> dict[str, Any]:
    """The `latency` event for one reply, from the caller's last sound to Ava's first one.

    The parts add up to the total. They are missing for a turn that was only recognised after the caller had gone
    quiet, such as a very short "yes": Pipecat then loses them, but not the total. The phone network's own delay
    is on top and cannot be seen from here.
    """
    if breakdown.measured_from is not MeasuredFrom.USER_SILENCE:
        return {"reply_delay_ms": round(total_secs * 1000), "parts": {}}
    parts: dict[str, float] = {}
    for c in breakdown.contributions:
        name = PARTS.get(c.key, "other")
        parts[name] = parts.get(name, 0) + c.duration_secs * 1000
    return {"reply_delay_ms": round(sum(parts.values())), "parts": {k: round(v) for k, v in parts.items()}}


class UsageObserver(BaseObserver):
    """Adds up what the call sent to each paid service."""

    def __init__(self, stt_model: str) -> None:
        super().__init__(observe_every_push=False)
        self._stt_model = stt_model
        self.audio_seconds = 0.0
        self.characters = 0
        self.tokens: dict[str, dict[str, int]] = {}

    async def on_push_frame(self, data: FramePushed) -> None:
        frame = data.frame
        if isinstance(frame, InputAudioRawFrame):
            # Counted here because all of it, silence too, is streamed to speech-to-text, and the service's own
            # last report can be lost when a hang-up cancels the pipeline.
            self.audio_seconds += len(frame.audio) / (2 * frame.num_channels * frame.sample_rate)
        elif isinstance(frame, MetricsFrame):
            for d in frame.data:
                if isinstance(d, TTSUsageMetricsData):
                    self.characters += d.value
                elif isinstance(d, LLMUsageMetricsData):
                    u, total = d.value, self.tokens.setdefault(d.model or "unknown", {})
                    for kind, count in (("input", u.prompt_tokens), ("output", u.completion_tokens),
                                        ("cache_read", u.cache_read_input_tokens),
                                        ("cache_write", u.cache_creation_input_tokens)):
                        total[kind] = total.get(kind, 0) + (count or 0)

    def usage(self, *, telephony: bool) -> dict[str, Any]:
        used: dict[str, Any] = {}
        if self.audio_seconds:
            used["deepgram"] = {self._stt_model: round(self.audio_seconds, 2)}
            if telephony:
                used["twilio"] = {"stream_seconds": round(self.audio_seconds, 2)}
        if self.tokens:
            used["claude"] = self.tokens
        if self.characters:
            used["cartesia"] = {"characters": self.characters}
        return used
