"""The recording survives a crash and disappears when declined."""

import signal
import subprocess
import sys
import wave

from leadagent.agent.recording import WavWriter

RATE = 8000
CHUNK = b"\x01\x00\x02\x00" * RATE  # one second of stereo


def read(path):
    with wave.open(str(path)) as w:
        return w.getnchannels(), w.getsampwidth(), w.getframerate(), w.readframes(w.getnframes())


def test_writes_a_wav(tmp_path):
    writer = WavWriter(tmp_path / "new" / "a.wav", RATE, 2)
    for _ in range(3):
        writer.append(CHUNK)
    assert read(writer.path) == (2, 2, RATE, CHUNK * 3)  # readable before close
    writer.close()
    assert read(writer.path)[3] == CHUNK * 3 and writer.seconds == 3


def test_killed_process_leaves_a_playable_file(tmp_path):
    path = tmp_path / "a.wav"
    code = f"""
import sys, time
from pathlib import Path
from leadagent.agent.recording import WavWriter
w = WavWriter(Path({str(path)!r}), {RATE}, 2)
for _ in range(3):
    w.append(b"\\x01\\x00\\x02\\x00" * {RATE})
print("ready", flush=True)
time.sleep(60)
"""
    process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline() == "ready\n"
    finally:
        process.send_signal(signal.SIGKILL)
        process.wait(10)
        process.stdout.close()
    audio = read(path)[3]
    assert len(audio) >= 2 * len(CHUNK) and audio == (CHUNK * 3)[: len(audio)]


def test_torn_last_chunk_does_not_break_the_file(tmp_path):
    writer = WavWriter(tmp_path / "a.wav", RATE, 2)
    writer.append(CHUNK)
    writer.append(CHUNK)
    with writer.path.open("ab") as f:  # died between writing audio and updating the header
        f.write(CHUNK[:1001])
    assert read(writer.path)[3] == CHUNK * 2


def test_deleted_recording_does_not_come_back(tmp_path):
    writer = WavWriter(tmp_path / "a.wav", RATE, 2)
    writer.append(CHUNK)
    writer.delete()
    writer.append(CHUNK)
    writer.close()
    assert not writer.path.exists() and writer.data_bytes == 0


def test_no_audio_no_file(tmp_path):
    writer = WavWriter(tmp_path / "a.wav", RATE, 2)
    writer.append(b"")
    writer.close()
    assert not writer.path.exists()
