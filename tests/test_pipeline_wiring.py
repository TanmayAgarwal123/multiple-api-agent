"""Builds the real Pipecat pipeline with dummy keys (no network) to catch API drift."""

import pytest
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.workers.runner import WorkerRunner

from leadagent.agent import bot


class DummyWebSocket:
    client_state = None
    application_state = None
    headers: dict = {}

    async def receive_text(self):  # pragma: no cover
        raise RuntimeError("not used")


async def test_pipeline_builds_and_registers_handlers(session, monkeypatch):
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
    assert session.end_call is not None


@pytest.mark.parametrize("seconds", [1])
def test_write_wav(tmp_path, seconds):
    import wave

    p = tmp_path / "x.wav"
    bot.write_wav(p, b"\x00\x00" * 2 * 8000 * seconds, 8000, 2)
    with wave.open(str(p)) as wf:
        assert wf.getnchannels() == 2 and wf.getframerate() == 8000 and wf.getnframes() == 8000 * seconds
