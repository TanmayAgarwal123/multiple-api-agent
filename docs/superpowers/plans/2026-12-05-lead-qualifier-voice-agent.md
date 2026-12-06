# Lead-Qualifier Voice Agent Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Outbound solar lead-qualification voice agent ("Ava") on a self-hosted Pipecat pipeline that calls real APIs mid-call and delivers the recording, transcript, summary and score by email + Slack + CRM.

**Architecture:** One FastAPI process. A compliance gate decides whether a call may be placed; Twilio (phone) or SmallWebRTC (browser) transport feeds a Pipecat pipeline (Silero VAD → Deepgram → Claude Haiku with tools → Cartesia) recorded by `AudioBufferProcessor`. Every step emits an event (SQLite + WebSocket) to a static dashboard. On hang-up a post-call worker runs idempotent steps.

**Tech Stack:** Python 3.12, uv, Pipecat 1.18, FastAPI, SQLModel/SQLite, httpx, twilio, anthropic, pytest + respx. Plain HTML/JS dashboard.

**Spec:** `docs/superpowers/specs/2026-12-05-lead-qualifier-voice-agent-design.md`

## Global Constraints

- Secrets only from `.env`; `.env.example` lists every key.
- Each integration has a real and a mock adapter; real is used when its credentials exist, mock otherwise; `FORCE_MOCKS=true` forces mocks (tests).
- Voice needs ANTHROPIC_API_KEY, DEEPGRAM_API_KEY, CARTESIA_API_KEY; everything else may be mocked.
- In-call model `claude-haiku-5-5`; post-call model `claude-sonnet-5-5`.
- Calling window 08:00–21:00 lead-local time; recording + AI disclosure in the first agent turn.

## Review Focus

1. Lead with no timezone / unknown state → compliance blocks with a clear reason, never crashes.
2. Integration timeout or HTTP error mid-call → tool returns `{"ok": false, ...}` and the agent keeps talking.
3. Call ends with empty transcript or no audio (instant hang-up) → post-call still completes, summary marks "no conversation".
4. Post-call step fails (e.g. Slack 500) → other steps still run, status recorded, retry endpoint re-runs only failed steps.
5. Lead asks not to be called → `add_to_dnc` persists, next call attempt is blocked.

---

### Task 1: Config, DB, events
**Files:** `src/leadagent/config.py`, `db.py`, `events.py`, `tests/test_events.py`
- Produces: `get_settings() -> Settings`; tables `Lead, Call, Event, DncEntry`; `init_db(path)`, `session_scope()`; `EventBus.publish(call_id, kind, data) -> Event`, `EventBus.subscribe() -> asyncio.Queue`.

### Task 2: Compliance gate
**Files:** `src/leadagent/compliance.py`, `tests/test_compliance.py`
- Produces: `check_call_allowed(lead, now_utc, dnc_phones) -> ComplianceResult(allowed, checks[list[Check(name, passed, detail)]])`; checks `consent`, `dnc`, `phone_format`, `calling_window`.
- Tests: allowed at 10:00 local; blocked at 22:00 local; blocked on DNC; blocked without consent; missing timezone → blocked "unknown timezone".

### Task 3: Integrations (real + mock)
**Files:** `src/leadagent/integrations/{base,geo,solar,calendar,crm,notify,telephony}.py`, `tests/test_integrations.py`
- Produces: `Integrations.from_settings(settings)` with `.geo.geocode(address)`, `.solar.estimate(lat, lon, monthly_bill)`, `.calendar.slots(tz, days)` / `.book(start, name, email, tz)`, `.crm.lookup(lead)` / `.sync(lead, summary)`, `.notify.email(...)` / `.slack(...)`, `.telephony.place_call(...)` / `.transfer(...)`; `.modes() -> dict[str, "live"|"mock"]`.
- Tests: PVWatts math via respx (bill $200 @ $0.30/kWh → 8000 kWh/yr usage), mock geocode deterministic, HTTP error → `IntegrationError`.

### Task 4: Agent tools + prompt
**Files:** `src/leadagent/agent/{prompt,tools,session}.py`, `tests/test_tools.py`
- Produces: `CallSession`, `build_tools(session) -> list[FunctionSchema]` (verify_address, estimate_savings, check_availability, book_appointment, transfer_to_human, add_to_dnc, end_call); `run_tool(session, name, fn)` wrapper emitting `tool_started/tool_finished/tool_failed` with latency.

### Task 5: Voice pipeline
**Files:** `src/leadagent/agent/bot.py`
- Produces: `run_call(transport, session, telephony: bool)`; saves stereo WAV to `data/recordings/{call_id}.wav`; publishes transcript events; schedules post-call on exit.

### Task 6: Post-call pipeline
**Files:** `src/leadagent/{summarize,postcall}.py`, `tests/test_postcall.py`
- Produces: `summarize(transcript, lead, facts) -> CallSummary`; `process_call(call_id, deps) -> dict[str, str]` running summary → crm → email → slack, skipping steps already `ok`.

### Task 7: API server + dashboard
**Files:** `src/leadagent/server.py`, `src/leadagent/seed.py`, `src/leadagent/static/{index.html,app.js,styles.css}`, `tests/test_server.py`
- Endpoints: `GET /api/status`, `GET/POST /api/leads`, `GET /api/calls`, `GET /api/calls/{id}`, `POST /api/calls`, `POST /api/calls/{id}/hangup`, `POST /api/calls/{id}/retry`, `POST /api/offer`, `WS /ws/twilio`, `POST /twilio/status/{id}`, `WS /ws/events`, `GET /recordings/{id}.wav`.

### Task 8: Docs
**Files:** `README.md`, `.env.example`, `docs/SETUP.md`, `docs/DEMO_SCRIPT.md`.
