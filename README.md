# SunPeak Voice Agent: outbound lead qualification over the phone

**[Take a call from Ava in your browser](https://tanmayagarwal123.github.io/multiple-api-agent/)**. No keys or sign-up. The showcase in `site/` is a static browser edition: a scripted conversation with pre-recorded voice lines, a live address search, live aerial photo and live NREL solar estimate, and a stereo recording you can download. The full agent below holds open conversations with Claude, Deepgram and Cartesia.

**Ava** is a voice AI agent that calls a solar lead, qualifies them, and uses **several real APIs
during the call**. She checks the address, quotes real solar savings, and books a site survey.
She can also transfer to a human. When the call ends, the **recording, transcript, summary and
lead score** go out automatically by **email, Slack and the CRM**.

Built from scratch on a self-hosted real-time voice pipeline (no managed voice platform).

```
                ┌──────── Dashboard (browser) ◄── WebSocket event stream ────────┐
                │                                                                 │
 POST /api/calls ─► Compliance gate ─► CRM lookup ─► Twilio dial / WebRTC        │
                   (consent, DNC,                        │                        │
                    format, local hours)                 ▼                        │
                        Pipecat pipeline (one per call)                           │
   audio in ─► Silero VAD ─► Deepgram STT ─► Claude Haiku ─► Cartesia TTS ─► audio out
                                                 │ tool calls          │ stereo recorder
                                                 ▼                     ▼
             OpenStreetMap geocode · NREL PVWatts · Cal.com · Twilio transfer · DNC list
                                                 │ on hang-up
                                                 ▼
             Post-call: Claude Sonnet summary + score ─► HubSpot ─► Email (WAV attached) ─► Slack
```

## What it shows

| | |
|---|---|
| **Real-time voice** | Pipecat pipeline with barge-in (you can interrupt), voice-to-voice latency measured each turn, 8 kHz phone and 16 kHz browser audio |
| **Tool use mid-call** | 7 tools. Each one is timed, streamed to the dashboard, and wrapped so a failing API never kills the call |
| **Compliance** | Pre-dial gate: consent, do-not-call, E.164 number format, 8am–9pm in the lead's timezone. Opt-outs are written to the DNC list live |
| **Recording delivery** | Stereo WAV (lead left, agent right), emailed as an attachment, linked in Slack, noted in HubSpot |
| **Reliability** | Post-call steps are idempotent with per-step status; *Retry failed* re-runs only what broke |
| **Runs without keys** | Every integration has a mock. *Dry run* plays a scripted call through the real tools. 40 tests, no network needed |

## Quick start

```bash
uv sync && cp .env.example .env
```

```bash
uv run python -m leadagent.server
```

Open http://localhost:8000 and click **Dry run** on a lead. For real voice and real phone calls,
see **[docs/SETUP.md](docs/SETUP.md)**. For the demo video, see **[docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md)**.

```bash
uv run pytest -q
```

## Code map

```
src/leadagent/
  server.py          FastAPI: REST, Twilio media-stream websocket, WebRTC offer, event websocket
  compliance.py      pre-dial gate (pure function, fully tested)
  agent/bot.py       Pipecat pipeline: STT -> LLM(tools) -> TTS, recording, transcript + latency events
  agent/tools.py     the 7 tools + run_tool (timing, events, error containment)
  agent/prompt.py    Ava's system prompt (disclosure, flow, guardrails)
  integrations/      live + mock adapters: geo, solar, calendar, crm, notify, telephony
  postcall.py        summary -> CRM -> email -> Slack, idempotent per step
  summarize.py       Claude structured output (forced tool call) with a rules fallback
  simulate.py        scripted dry run through the real tools
  static/            dashboard (plain HTML/CSS/JS, no build step)
```

## Design notes

- **Why self-hosted Pipecat, not a managed platform:** you control latency, turn-taking,
  recording format and the data path, which is where a voice-agent company's moat is.
- **Haiku in the call, Sonnet after it:** the in-call model is chosen for time-to-first-token.
  The post-call model is chosen for judgment, and it uses a forced tool call so the output
  always matches the schema.
- **Hang-up after the goodbye:** ending tools return `run_llm=False` and push `EndWorkerFrame`
  downstream, so the goodbye finishes playing before the line drops.
- **Next steps at scale:** Redis event bus and a worker pool behind a dialer queue, a
  transcript-replay eval harness on every prompt change, SMS/RCS follow-up, answering-machine
  detection with voicemail drop.
