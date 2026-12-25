"""A phone line without a phone: a scripted caller talks to the real pipeline in real time.

Speech-to-text, Claude and the voice are the real services; the tools behind them are mocks and nobody is called.
"""

from __future__ import annotations

import asyncio
import time

import numpy as np
from pipecat.frames.frames import InputAudioRawFrame, OutputAudioRawFrame
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport, TransportParams

from leadagent.speech_test import speech_end

RATE = 8000
FRAME = RATE // 50  # 20 ms, what Twilio sends
AVA_IS_DONE_S = 1.5  # this long without a sound from Ava means it is the caller's turn


class _Input(BaseInputTransport):
    async def start(self, frame) -> None:
        await super().start(frame)
        await self.set_transport_ready(frame)


class _Output(BaseOutputTransport):
    """Plays at the speed of a real line, and remembers when Ava was last heard."""

    def __init__(self, params: TransportParams) -> None:
        super().__init__(params)
        self.last_sound = 0.0
        self.reply_at = 0.0  # first sound since the caller last began to speak
        self._free_at = 0.0

    async def start(self, frame) -> None:
        await super().start(frame)
        await self.set_transport_ready(frame)

    async def write_audio_frame(self, frame: OutputAudioRawFrame) -> bool:
        now = time.monotonic()
        self._free_at = max(self._free_at, now) + len(frame.audio) / (2 * frame.num_channels * frame.sample_rate)
        if np.abs(np.frombuffer(frame.audio, np.int16)).max(initial=0) > 200:
            self.last_sound = self._free_at
            self.reply_at = self.reply_at or now
        await asyncio.sleep(self._free_at - now)
        return True


class LoopbackTransport(BaseTransport):
    def __init__(self) -> None:
        super().__init__()
        params = TransportParams(audio_in_enabled=True, audio_out_enabled=True)
        self._in, self._out = _Input(params), _Output(params)
        self.delays_ms: list[int] = []  # what the caller waited, timed on the line and not by the pipeline
        self._register_event_handler("on_client_connected")
        self._register_event_handler("on_client_disconnected")

    def input(self) -> _Input:
        return self._in

    def output(self) -> _Output:
        return self._out

    async def call(self, lines: list[np.ndarray], *, limit_s: float = 150) -> int:
        """Play the caller, then hang up. Returns the number of lines spoken."""
        await self._call_event_handler("on_client_connected", None)
        started = due = time.monotonic()
        waiting, speech, spoken, last_line_at = list(lines), np.zeros(0, np.int16), 0, 0.0
        last_word_at = 0.0
        while time.monotonic() - started < limit_s:
            heard = self._out.last_sound
            if last_word_at and self._out.reply_at:
                self.delays_ms.append(round((self._out.reply_at - last_word_at) * 1000))
                last_word_at = 0.0
            if not len(speech) and heard > last_line_at and time.monotonic() - heard > AVA_IS_DONE_S:
                if not waiting:
                    break
                speech, spoken = waiting.pop(0), spoken + 1
                last_line_at = time.monotonic() + len(speech) / RATE
                last_word_at, self._out.reply_at = time.monotonic() + speech_end(speech), 0.0
            chunk, speech = speech[:FRAME], speech[FRAME:]
            chunk = np.pad(chunk, (0, FRAME - len(chunk)))
            await self._in.push_audio_frame(InputAudioRawFrame(chunk.tobytes(), RATE, 1))
            due += FRAME / RATE
            await asyncio.sleep(max(0, due - time.monotonic()))
        await self._call_event_handler("on_client_disconnected", None)
        return spoken
