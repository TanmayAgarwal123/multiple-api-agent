# Outbound Lead-Qualification Voice Agent — Design

Date: 2026-12-05
Status: Draft for approval

## Intent and why

A take-home from the founder of Clerk (clerk.ai): *"build a test agent in any voice
platform that is able to interact with multiple APIs and send the recording."*
The deliverable is judged through a demo video, and the goal is to be selected as
**founding engineer**.

Clerk sells outbound AI voice/messaging agents that qualify leads, then book a
meeting or warm-transfer to a human, with heavy emphasis on TCPA compliance and CRM
sync. So the demo is a **miniature Clerk**: it shows the founder that we understand
their product and can build the hard parts (real-time voice, tool orchestration,
compliance, post-call pipeline) ourselves.

## Goals

1. A real phone call: the agent dials a lead (our own phone in the demo), holds a
   natural, interruptible conversation, and qualifies them.
2. Multiple real APIs used **during** the call, not just after.
3. After hang-up, the recording (plus transcript, summary, lead score) is delivered
   automatically by email and Slack, and the CRM is updated.
4. A live dashboard that makes every step visible on screen for the video.
5. Code a founder would trust: typed, tested, structured, one-command run.

## Non-goals

- Multi-tenant SaaS, auth, billing.
- Inbound calls, SMS/RCS/WhatsApp channels (mention as next steps only).
- Horizontal scale to 1000s of concurrent calls (design for it, don't build it).

## Anti-goals (failure even if it "works")

- Latency so high the conversation feels robotic (target < ~1s voice-to-voice).
- Agent talks over the lead or cannot be interrupted.
- A demo that only works on the happy path — the video must show at least one
  guardrail firing (e.g. call blocked outside legal hours / DNC).
- A pile of scripts with hardcoded keys.

## Approaches considered

| Approach | Trade-off |
|---|---|
| **Own pipeline: Pipecat + Twilio + Deepgram + Claude + Cartesia** (chosen) | Shows the in-house voice engineering Clerk does (latency, barge-in, recording control). More work; latency tuning is the main risk. |
| Vapi (managed) + custom backend | Fastest and most polished, but shallower, and Vapi is a Clerk competitor. |
| LiveKit Agents | Similar depth, but SIP-trunk setup adds friction invisible in the video. |

**Picked: own pipeline (Pipecat)** — by the user.

## The scenario

**SunPeak Solar** (fictional) gets a web lead. The agent ("Ava") calls them:

1. **Pre-dial compliance gate** — look up lead in CRM; check local calling window
   (8am–9pm in the lead's timezone, derived from their ZIP/phone), internal DNC
   list, and consent flag. Blocked calls are logged with the reason and never dialed.
2. **Call** — Ava confirms identity, discloses AI + recording, then qualifies:
   homeowner?, roof age/shade, average monthly electric bill, timeline, address.
3. **In-call tools** (LLM function calls):
   - `verify_address` — geocode + service-area check (Google Maps Geocoding, or
     free fallback OpenStreetMap Nominatim).
   - `estimate_savings` — solar potential from NREL PVWatts API (free key) using the
     geocoded lat/lon and their bill → quoted live on the call ("about $X/yr").
   - `check_availability` / `book_appointment` — Cal.com API for a site-survey slot.
   - `transfer_to_human` — Twilio warm transfer to a configured number.
   - `end_call` — with disposition (qualified / not_qualified / callback / dnc_request).
   - `add_to_dnc` — if the lead asks not to be called again (compliance).
4. **Post-call pipeline** (triggered by Twilio recording-ready webhook):
   - Download dual-channel recording from Twilio → store (local disk; S3-compatible
     optional).
   - Transcript (already captured in-call; optionally re-transcribe recording with
     Deepgram for accuracy) → Claude produces summary, structured qualification
     fields, lead score 0–100, next action.
   - Update CRM (HubSpot free developer account: contact properties + note + deal stage).
   - Send **email** (Resend) with recording attached + summary, and **Slack**
     message (incoming webhook / bot) with summary and recording link.

## Architecture

```
            ┌──────────── Dashboard (browser) ◄── WebSocket event stream ─┐
            │                                                            │
  POST /calls ──► Orchestrator (FastAPI) ──► Compliance gate ──► Twilio REST: create call
                         │                                             │
                         │◄──── TwiML <Connect><Stream> websocket ─────┘
                         ▼
                 Pipecat pipeline per call:
   Twilio audio → Silero VAD → Deepgram STT → Claude (tools) → Cartesia TTS → Twilio
                         │ tool calls
                         ▼
           Tool layer: CRM · Geocode · NREL · Cal.com · Twilio transfer · DNC
                         │ on hang-up + recording webhook
                         ▼
        Post-call worker: fetch recording → summarize/score → CRM → Email → Slack
```

- **Language/stack:** Python 3.12, FastAPI, Pipecat, `uv` for deps, Pydantic
  settings, SQLite (via SQLModel) for calls/events/DNC, pytest.
- **LLM:** Claude Haiku 5.5 (`claude-haiku-5-5`) in the call loop for latency;
  Claude Sonnet 5.5 for post-call summary/scoring.
- **Event bus:** every pipeline/tool/compliance event is written to SQLite and
  pushed to the dashboard over WebSocket — this is the "show your work" surface.
- **Tool layer:** each integration is a small adapter class behind an interface,
  with a **mock implementation** selected by config, so the whole system runs and
  tests pass without every API key. Real adapters used in the demo.
- **Resilience:** timeouts + one retry on each tool; on failure the agent says
  something graceful ("let me have a specialist follow up on that") rather than
  stalling; post-call steps are idempotent and each step's status is recorded so a
  failed email can be retried.
- **Browser test mode:** Pipecat WebRTC transport so the agent can be talked to from
  the dashboard without spending on phone calls during development.
- **Exposure:** ngrok (or cloudflared) tunnel for Twilio webhooks in local dev.

## Dashboard

Single page: "New call" form (pick seeded lead) → live view with transcript
streaming, a timeline of tool calls with latency per call, compliance checks as
pass/fail chips, and after the call: audio player, summary, score, and delivery
status (CRM ✓ Email ✓ Slack ✓). A calls list shows history including blocked calls.

## Demo video storyboard (for the builder to make possible)

1. Dashboard: attempt to call a lead whose local time is 10pm → blocked by compliance.
2. Call the real lead (our phone): interrupt Ava mid-sentence, ask an off-script
   question, give an address → savings estimate quoted live → book a slot.
3. Hang up → watch post-call pipeline tick → show email with recording, Slack
   message, HubSpot contact updated.
4. 60s code walkthrough + latency numbers.

## Constraints

- Paid/registered accounts needed: Twilio (number + credit), Deepgram, Anthropic,
  Cartesia; free: NREL, Cal.com, HubSpot dev, Resend, Slack workspace, ngrok.
- As of 2026-12-05 the user has none of these accounts yet: build proceeds against
  mock adapters and browser test mode; real keys are added before the demo recording.
- Secrets in `.env` only, never committed; `.env.example` documents every key.
- Recording disclosure spoken at call start (two-party-consent states).

## Decided

- Platform: own Pipecat pipeline (user).
- Use case: outbound lead qualification for home solar (my call, mirrors Clerk's
  home-services vertical; NREL gives a real "wow" API moment).
- Delivery: email + Slack + CRM (my call).

## Left to the builder

- Exact prompt wording, latency tuning parameters, dashboard visual details.
- Whether re-transcription of the recording is worth the extra cost.
- Frontend tech: plain HTML + a small JS file served by FastAPI (no build step) is
  the default; switch only if it gets unwieldy.
