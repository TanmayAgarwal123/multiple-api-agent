"""When a call may be recorded, and crash-safe WAV writing."""

from __future__ import annotations

import struct
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import BinaryIO

from leadagent import audit
from leadagent.agent.disclosure import opening_text
from leadagent.agent.session import CallSession
from leadagent.audit import AuditKind

HEADER_BYTES = 44
SAMPLE_WIDTH = 2  # 16-bit PCM


class WavWriter:
    """Appends PCM audio to a WAV file that is readable after every append.

    The audio is written before the header that counts it, so a crash loses at most the last chunk.
    The file is created by the first append. Safe to call from worker threads.
    """

    def __init__(self, path: Path, rate: int, channels: int) -> None:
        self.path, self.rate, self.channels = path, rate, channels
        self.data_bytes = 0
        self._file: BinaryIO | None = None
        self._closed = False
        self._lock = threading.Lock()

    @property
    def seconds(self) -> float:
        return self.data_bytes / (SAMPLE_WIDTH * self.channels * self.rate)

    def append(self, audio: bytes) -> None:
        """Ignored once closed or deleted, so a late chunk cannot bring a deleted recording back."""
        with self._lock:
            if self._closed or not audio:
                return
            if self._file is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._file = self.path.open("wb")
                self._write_header()
            self._file.seek(HEADER_BYTES + self.data_bytes)
            self._file.write(audio)
            self._file.flush()
            self.data_bytes += len(audio)
            self._write_header()

    def close(self) -> None:
        with self._lock:
            self._close()

    def delete(self) -> None:
        with self._lock:
            self._close()
            self.data_bytes = 0
            self.path.unlink(missing_ok=True)

    def _close(self) -> None:
        self._closed = True
        if self._file:
            self._file.close()
            self._file = None

    def _write_header(self) -> None:
        frame = SAMPLE_WIDTH * self.channels
        header = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF", HEADER_BYTES - 8 + self.data_bytes, b"WAVE", b"fmt ", 16, 1, self.channels,
            self.rate, self.rate * frame, frame, SAMPLE_WIDTH * 8, b"data", self.data_bytes,
        )  # fmt: skip
        assert self._file is not None
        self._file.seek(0)
        self._file.write(header)
        self._file.flush()


class CallRecorder:
    """Keeps audio only from the moment the whole disclosure was heard until the lead objects or hangs up."""

    def __init__(self, session: CallSession, writer: WavWriter) -> None:
        self.session, self.writer = session, writer
        self.opening = opening_text(session.settings, session.lead)
        self.on = False
        self.start_capture: Callable[[], Awaitable[None]] | None = None  # set by the pipeline

    def may_start(self, delivered: bool) -> bool:
        return delivered and not self.session.recording_declined and not self.session.opted_out

    async def disclosure_result(self, delivered: bool, attempt: int) -> None:
        """One attempt to speak the disclosure is over; `delivered` means the lead heard all of it."""
        session = self.session
        audit.append(AuditKind.DISCLOSURE_SPOKEN, phone=session.lead.phone, call_id=session.call_id,
                     data={"text": self.opening, "delivered": delivered, "attempt": attempt}, now=session.clock())
        await session.emit("disclosure", delivered=delivered, attempt=attempt)
        if not self.may_start(delivered):
            return
        audit.append(AuditKind.RECORDING_STARTED, phone=session.lead.phone, call_id=session.call_id, data={},
                     now=session.clock())
        await session.emit("recording_started")
        self.on = True
        if self.start_capture:
            await self.start_capture()

    def append(self, audio: bytes) -> None:
        if self.on:
            self.writer.append(audio)

    def delete(self) -> None:
        self.on = False
        self.writer.delete()

    def finish(self) -> Path | None:
        """Close the file and return its path, or None if there is no recording to keep."""
        self.writer.close()
        return None if self.session.recording_declined or not self.writer.data_bytes else self.writer.path
