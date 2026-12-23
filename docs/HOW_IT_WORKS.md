# How it works: a complete guide to this project

Read this to understand every part of the project well enough to explain it, defend the choices, and extend it. It covers what we built, why it is built that way, how each piece works down to the algorithms, and what happened while building it.

---

## 1. What we built, in one paragraph

**SunPeak Voice Agent** is an outbound lead-qualification voice agent for a made-up residential solar company. When a lead fills out a "get a solar quote" form, a sales team wants someone to call them fast, find out whether they are a real prospect, and book an in-home survey. Our AI agent, **Ava**, does that call:

- She checks that calling is legal before dialing.
- She talks naturally, and the lead can interrupt her.
- During the call she uses real APIs: geocoding the address, estimating solar savings with a government model, checking a calendar, booking a slot, transferring to a human, and adding the lead to the do-not-call list.
- She records the call.
- After hanging up, Claude writes a summary and a score, then the system updates the CRM, emails the recording as an attachment, and posts to Slack.
- A live dashboard shows every step as it happens.

The assignment was: *"build a test agent in any voice platform that is able to interact with multiple APIs and send the recording."* The theme was chosen because Clerk (clerk.ai) sells exactly this kind of agent: outbound lead qualification with TCPA compliance, CRM sync, and warm transfer. The demo speaks their language.

---

## 2. Core concepts you need first

### 2.1 How a voice AI conversation works (the "cascade")
A voice agent is a loop of four specialist models. This design is called a **cascaded pipeline**:

| Step | What it does | What we used |
|---|---|---|
| **VAD** (voice activity detection) | Decides *when* the person is speaking and when they stopped | **Silero VAD** (a small neural net that runs locally on CPU) |
| **STT** (speech-to-text) | Turns audio into words, streaming as you speak | **Deepgram Nova-3** |
| **LLM** (the brain) | Decides what to say next and which tool to call | **Claude Haiku** (`claude-haiku-5-5`) |
| **TTS** (text-to-speech) | Turns the reply into a natural voice, streaming | **Cartesia** |

The alternative is a **speech-to-speech** model (audio in, audio out, one model). We chose the cascade because:
- you can swap any piece (a different voice or STT vendor),
- you get a text transcript for free (needed for the CRM, the summary and compliance),
- tool calling is more reliable with a text LLM,
- it's what production platforms like Clerk, Retell, Vapi and Bland build on.

### 2.2 Latency: the number that matters most
**Voice-to-voice latency** is the time from when the person stops talking to when the agent starts talking. Humans expect about 500–800 ms. Above roughly 1.5 s it feels robotic. Every part of the design chases this number:
- **Streaming everywhere:** STT sends partial words while you speak. The LLM streams tokens. TTS starts speaking the first sentence before the LLM has finished the second.
- **A fast model for the live call:** Haiku is used during the call. The slower, smarter Sonnet is used *after* the call, where latency doesn't matter.
- **Prompt caching** (`enable_prompt_caching=True`): the long system prompt is cached by Anthropic, so each turn processes fewer fresh tokens and responds faster.
- **Short replies:** the prompt caps replies at about 30 words and `max_tokens=300`.
- **Filler phrases:** "Let me pull that up" is spoken while a tool runs, so silence never feels dead.
- **We measure it:** the dashboard shows `voice_to_voice_ms` for every turn.

### 2.3 Barge-in (interruptions)
If the lead talks while Ava is speaking, Ava should stop at once. In Pipecat, when VAD detects the user speaking, it sends an **interruption frame** through the pipeline. TTS stops, queued audio is dropped, and the LLM's half-finished answer is marked `interrupted`. The transcript shows this, and the dashboard marks interrupted bubbles. Pipecat 1.x turns this on by default.

### 2.4 Tool calling (function calling)
Claude is given a list of **tools**. Each has a name, a description and a JSON schema for its arguments. When Claude decides it needs one, it emits a structured call such as `estimate_savings({"monthly_bill_usd": 200})` instead of text. Our code runs the real API, returns a JSON result, and Claude continues the conversation using that result. This is how "an agent that interacts with multiple APIs" works: the LLM decides *when* and *with what arguments*, and the code decides *how*.

### 2.5 Frames (Pipecat's mental model)
Pipecat is a Python framework for real-time voice agents. Everything is a **frame**: audio chunks, transcription text, LLM tokens, "user started speaking", "end the call". Frames flow through a **pipeline**, a list of **processors**, each of which handles some frames and passes the rest along. Frames normally flow **downstream** (input to output), and some control frames flow **upstream**.

---

## 3. Tech stack, and why each piece

| Layer | Choice | Why |
|---|---|---|
| Language | **Python 3.12** | Pipecat and the AI SDKs are Python-first. Modern typing. |
| Package manager | **uv** | Very fast, with lockfile-reproducible installs (`uv.lock`). |
| Voice framework | **Pipecat 1.18** | Open source, so we own the pipeline rather than renting a black box. That shows real engineering instead of drag-and-drop. |
| Web server | **FastAPI + Uvicorn** | Async (needed to run many calls and WebSockets at once), with typed request bodies. |
| Database | **SQLite via SQLModel** | Zero setup. SQLModel = SQLAlchemy + Pydantic, so one class is both the DB table and the validated model. |
| HTTP client | **httpx (async)** | Non-blocking calls to outside APIs, so a slow API never freezes a live call. |
| Telephony | **Twilio** Programmable Voice + Media Streams | The standard for phone calls. Media Streams send raw call audio over a WebSocket. |
| Browser calling | **WebRTC** (Pipecat SmallWebRTC) | Talk to Ava from the browser mic with no phone number, so you can demo for free. |
| Live call LLM | **Claude Haiku** | Fastest Claude, so lowest latency, and good at tool use. |
| Summary LLM | **Claude Sonnet** | Smarter, for accurate structured extraction after the call. |
| STT | **Deepgram Nova-3** | Low latency, accurate on phone audio, supports *keyterms* (we boost "SunPeak" and "solar"). |
| TTS | **Cartesia** | Very low time-to-first-audio, natural voice. |
| VAD | **Silero** | Free, local, accurate. |
| Tests | **pytest, pytest-asyncio, respx** | respx fakes HTTP responses so integration tests never hit real APIs. |
| Lint | **ruff** | Fast linter and formatter, line length 120. |
| Frontend | Plain **HTML/CSS/JS** | No build step. One page that talks to the server over a WebSocket. |

### The outside APIs (the "multiple APIs")
| API | Used for | Live or mock |
|---|---|---|
| **OpenStreetMap Nominatim** | Geocode the address to lat/lon and state | Live (free, no key) |
| **NREL PVWatts v8** (US government solar model) | How much electricity 1 kW of panels makes per year at that location | Live (`DEMO_KEY`) |
| **Cal.com v2** | Find open survey slots, book one | Mock until a key is added |
| **HubSpot CRM** | Find or create the contact, set lead status, attach a note | Mock until a token is added |
| **Resend** | Email the summary with the **WAV recording attached** | Mock (writes to `data/outbox/`) until a key is added |
| **Slack incoming webhook** | Post a summary card with a recording link | Mock until a webhook is added |
| **Twilio** | Place the outbound call, warm transfer | Needed only for real phone calls |
| **Anthropic, Deepgram, Cartesia** | The voice brain, ears and mouth | Needed for real voice |

---

## 4. Architecture

```
                         ┌──────────────── Dashboard (browser) ────────────────┐
                         │ lead cards · live transcript · tool timeline ·       │
                         │ latency · result card · audio player                 │
                         └──────▲───────────────────────────┬──────────────────┘
                                │ WebSocket /ws/events      │ REST /api/*  + WebRTC /api/offer
                                │                           ▼
┌───────────────────────────────┴──────────────── FastAPI server ──────────────────────────────┐
│                                                                                               │
│  POST /api/calls ──► Compliance gate ──blocked──► event "call_blocked" (never dials)          │
│                         │ allowed                                                             │
│                         ▼                                                                     │
│                   CRM lookup ──► start session (browser / phone / dry-run)                    │
│                                         │                                                     │
│   ┌──────────────── Voice pipeline (Pipecat), one per call ───────────────────┐               │
│   │ transport.in → Deepgram STT → user aggregator(+Silero VAD) → Claude Haiku │               │
│   │   → Cartesia TTS → transport.out → stereo recorder → assistant aggregator │               │
│   │                         │ tool calls                                      │               │
│   │                         ▼                                                 │               │
│   │   verify_address · estimate_savings · check_availability · book_appointment│              │
│   │   transfer_to_human · add_to_dnc · end_call                               │               │
│   └─────────────────────────┬─────────────────────────────────────────────────┘               │
│                             ▼ call ends: WAV + transcript + facts saved                       │
│   Post-call pipeline:  Claude Sonnet summary → CRM → Email (+WAV) → Slack                     │
│                                                                                               │
│   EventBus: every step → saved to SQLite + pushed to dashboard live                           │
└───────────────────────────────────────────────────────────────────────────────────────────────┘
        Integrations layer: each API has a LIVE adapter and a MOCK adapter (same interface)
```

### Code map
```
src/leadagent/
  config.py            settings from .env (pydantic-settings)
  db.py                tables: Lead, Call, Event, DncEntry + helpers
  events.py            EventBus: persist + fan out to dashboards
  compliance.py        pre-dial TCPA-style gate
  seed.py              5 demo leads, each showing a different scenario
  server.py            FastAPI app: REST, WebSockets, WebRTC, Twilio
  agent/
    session.py         CallSession: per-call state (transcript, facts, disposition)
    prompt.py          Ava's system prompt
    tools.py           the 7 tools + error containment + Pipecat adapter
    bot.py             the real-time voice pipeline + recording
  integrations/        base.py (HTTP + retry), geo, solar, calendar, crm, notify, telephony
  summarize.py         Claude structured summary + rule-based fallback
  postcall.py          summary → CRM → email → Slack, retryable per step
  simulate.py          scripted "dry run" conversation using the real tools
  static/              dashboard (index.html, styles.css, app.js)
tests/                 40 tests
```

---

## 5. The life of one call, step by step

### Step 1: You click a button on the dashboard
The dashboard sends `POST /api/calls {lead_id, mode}`. The mode is `browser` (talk through your mic), `phone` (Twilio dials a real number) or `simulated` (the dry run).

### Step 2: The compliance gate runs (`compliance.py`)
Before anything is dialed, four checks run. They **always all run, with no short-circuit**, so the dashboard can show the full checklist:
1. **Consent:** does the lead have prior express consent on file? (TCPA requires this for automated calls.)
2. **DNC:** is the phone number on the internal do-not-call list?
3. **Phone format:** is it valid **E.164**? The regex `^\+[1-9]\d{7,14}$` means a plus sign, a country code that doesn't start with 0, and 8–15 digits.
4. **Calling window:** is it between **8:00 and 21:00 in the lead's local time**? (TCPA quiet hours.)
   - Timezone algorithm: use the lead's explicit timezone if set; otherwise look up their **state** in `STATE_TZ` (the main timezone of each US state). If neither is known, **block**. It fails safe: when unsure, don't call.
   - Convert the current UTC time to that timezone and check `8 <= hour < 21`.

`allowed = all(checks passed)`. If blocked, the call is saved with status `blocked` and the reason, and it is **never dialed**. That's why "James Carter" (on DNC) and "Kevin Brooks" (no consent) are in the seed data: they show the gate working.

### Step 3: Pre-dial CRM lookup
Before calling, we ask the CRM whether this lead is already known. A real system does this to avoid calling existing customers, and it shows up as an event.

### Step 4: The call connects
- **Browser mode:** the browser creates a WebRTC "offer" (an SDP description of its audio), sends it to `POST /api/offer`, and gets an "answer". Audio then flows peer-to-peer between your browser and the server.
- **Phone mode:** we ask Twilio to call the lead. We give Twilio **TwiML** (Twilio's XML) that says "when they answer, `<Connect><Stream>` the audio to our WebSocket `/ws/twilio`", and we pass our `call_id` as a custom parameter so we know which session the audio belongs to. Twilio sends 8 kHz μ-law audio as base64 in JSON messages, and Pipecat's `TwilioFrameSerializer` converts it both ways. Public reachability comes from **ngrok** (a tunnel from a public URL to your laptop).
- **Dry run:** no audio. A script plays the lead's lines, but the **real tools** run and the **real post-call delivery** happens.

### Step 5: The voice pipeline runs (`agent/bot.py`)
```
transport.input → STT → user_agg → LLM → TTS → transport.output → recorder → assistant_agg
```
- **transport.input:** raw audio frames from the browser or phone.
- **Deepgram STT:** streams transcription text frames.
- **User aggregator + Silero VAD:** collects the user's words into one "user turn". The VAD decides when the turn is over, then adds the message to the shared **LLM context** (the conversation history) and triggers the LLM.
- **Claude (AnthropicLLMService):** streams text tokens or emits tool calls.
- **Cartesia TTS:** turns text into audio as it streams in.
- **transport.output:** plays the audio to the lead.
- **Recorder (AudioBufferProcessor, 2 channels):** records **stereo**: left = lead, right = Ava. Stereo means you can later analyze each speaker separately (talk ratio, interruptions), which is how call-center recordings are usually kept.
- **Assistant aggregator:** adds what Ava *actually said* (cut short if interrupted) to the context, so the LLM's memory matches reality.

**Kick-off:** when the client connects, we add a message "The lead just answered. Give your opening line." and queue an `LLMRunFrame`, so Ava speaks first, as an outbound caller should.

**Sample rates:** 8000 Hz for phone (phone audio is narrowband), 16000 Hz for browser.

**Event hooks** turn pipeline activity into dashboard events:
- `on_user_turn_stopped` → log the lead's line and start the latency timer
- `on_assistant_turn_started` → stop the timer and emit `latency` (voice_to_voice_ms)
- `on_assistant_turn_stopped` → log Ava's line, including whether she was interrupted
- `on_audio_data` → write the WAV file and emit `recording_saved`
- `on_client_disconnected` → stop recording and cancel the pipeline

### Step 6: Ava follows the prompt (`agent/prompt.py`)
The system prompt is built for each call and includes the lead's name, address, **local time**, and notes. Its key design points:
- **Disclosure first:** she says she's an AI and that the call is recorded. This is legally important, and honest.
- **A clear flow:** opening, then one qualifying question at a time (homeowner, address, bill, roof, timeline), then offer slots, book, and close.
- **An explicit qualification rule:** homeowner + in service area + bill ≥ $75/mo + roof not heavily shaded.
- **Voice-specific rules:** short turns, no markdown or lists (TTS would read the symbols), numbers said the way a person says them, and a filler phrase before slow tools.
- **Guardrails:** never invent prices or give tax or legal advice; honestly say yes if asked "are you a robot?"; never ask for an SSN or payment details; if a tool fails, don't mention technical errors.
- **Escape routes:** "talk to a person" leads to `transfer_to_human`, and "stop calling me" leads to `add_to_dnc` and a polite exit.

### Step 7: Tools run (`agent/tools.py`)
| Tool | What it does |
|---|---|
| `verify_address` | Geocodes the address with Nominatim, then checks the state against `SERVICE_STATES`. Saves `in_service_area`. |
| `estimate_savings` | Gets the site's solar yield from NREL, sizes the system, and returns kW, yearly and 25-year savings, and offset %. |
| `check_availability` | Gets up to 4 open slots, turned into speakable text ("Tuesday, December 8 at 2:00 PM") **in the lead's timezone**. |
| `book_appointment` | Books by `slot_id`, an index into the slots just offered, so the LLM can't make up a time. |
| `transfer_to_human` | On a phone call, tells Twilio to swap the live call's TwiML to `<Say>…</Say><Dial>advisor</Dial>`. That's a warm transfer. |
| `add_to_dnc` | Writes the number to the DNC table, so future calls are blocked by the gate. |
| `end_call` | Records the disposition (`qualified`, `not_qualified`, `callback`, `dnc_request`, `transferred`) and hangs up. |

**Three important engineering patterns here:**
1. **Tools are plain async functions** `(session, args) -> dict`, separate from Pipecat. That makes them unit-testable without audio. `build_tools` wraps them as Pipecat `FunctionSchema`s.
2. **Error containment (`run_tool`):** a tool **never crashes the call**. API failures and even code bugs become `{"ok": false, "error": ...}`. Claude gets that result and, as the prompt tells it, says "a specialist will follow up with that detail" and carries on. Every tool emits `tool_started`, then `tool_finished` or `tool_failed`, with **timing in ms**, which the dashboard shows.
3. **Clean hang-up:** for the ending tools (`end_call`, `transfer_to_human`), we return the result with `run_llm=False`, so Claude doesn't speak again. Then we push an `EndWorkerFrame` **downstream**. Because frames are processed in order, the goodbye sentence already queued for TTS finishes playing *before* the end frame arrives, so Ava never gets cut off mid-goodbye.

### Step 8: The call ends and its data is saved
The transcript, the facts the tools collected (address, estimate, appointment), the disposition, and the recording path are written to the `Call` row.

### Step 9: The post-call pipeline runs (`postcall.py`)
Four steps in order: **summary → CRM → email → Slack.**
- **Summary (`summarize.py`):** sends the transcript, lead and facts to **Claude Sonnet** with a **forced tool call** (`tool_choice = record_call_summary`). The tool's input schema is generated from a Pydantic model (`CallSummary`), so Claude *must* return valid JSON with fixed fields: summary, qualified, score 0–100, homeowner, bill, roof, timeline, objections, sentiment and next_action. We then validate it with Pydantic. This is the most reliable way to get structured data from an LLM.
  - The scoring rubric is in the prompt: 80–100 booked and clearly qualified, 50–79 qualified but not booked, 20–49 weak fit, 0–19 not a fit or a DNC request.
  - **Fallback:** if there's no key, or Claude fails, a **rule-based** summary runs instead. It's deterministic: a base score by disposition (qualified 70, transferred 65, callback 40, not_qualified 15, dnc 0), +20 if booked, +10 if the bill is ≥ $150, capped at 100. Delivery never blocks on the LLM.
- **CRM:** HubSpot search by email or phone, then update or create the contact, set `hs_lead_status` from the disposition, and attach a note with the summary and recording link.
- **Email:** an HTML email (summary, facts table, full transcript) via Resend, with the **WAV attached** (base64-encoded). This is the "send the recording" part of the assignment.
- **Slack:** a Block Kit card with the score, facts and a "Play recording" link.

**Idempotency, a key design idea:** each step saves its own status (`ok` or `failed`) on the call. Running `process_call` again **skips steps that are already `ok`**. So if Slack fails, "Retry failed" re-runs only Slack, and you never send duplicate emails or duplicate CRM notes. Steps that need the summary check that it exists first.

### Step 10: The dashboard updates live
Every `emit` / `bus.publish` (1) **saves** an `Event` row to SQLite (an audit trail, so you can replay a call) and (2) pushes it into every connected dashboard's queue, which goes out over `/ws/events`. If a dashboard tab is slow and its queue (1000 items) fills, events for that tab are **dropped rather than blocking the call**: a live call is more important than a UI.

---

## 6. The algorithms in detail

### 6.1 Solar sizing (`integrations/solar.py`)
1. NREL PVWatts is called for a **1 kW** system at the lead's lat/lon (south-facing, 20° tilt, 14% losses). It returns `ac_annual`, the kWh per year that 1 kW makes **at that exact location**. This is the *site yield*.
2. Yearly usage = `monthly_bill × 12 / rate`, with the rate defaulting to $0.30/kWh.
3. System size = `usage / yield`, rounded to 0.1 kW and **capped at 15 kW** (a typical home maximum).
4. Production = `size × yield`. Offset = `min(production / usage, 100%)`.
5. Savings = `min(production, usage) × rate`. You can't save more than your bill.

**Worked example (verified live):** a Phoenix home with a $200/mo bill. Usage = 200 × 12 / 0.30 = **8,000 kWh/yr**. Phoenix yield ≈ 1,740 kWh per kW, so the size is about **4.6 kW** and savings about **$2,400/yr**. Ava says: "about two thousand four hundred dollars a year."

The mock uses a simple formula where yield drops with latitude, so the offline numbers are still believable.

### 6.2 Compliance window
This is timezone conversion (`zoneinfo`) and an hour-range check, with the state → timezone table as a fallback and fail-safe blocking when unsure. See Step 2.

### 6.3 Mock geocoder matching
It matches full state names first, then two-letter codes **only as whole words**. This was a real bug: "Columbus" contains "CO" and matched Colorado. The fix uses whole-word matching.

### 6.4 HTTP retry (`integrations/base.py`)
Every outside call has a **6 s timeout (3 s to connect)** and **one retry** on network errors or 5xx server errors. It does **not** retry on 4xx, because a bad request won't fix itself. Errors become `IntegrationError(service, message)`, which is safe to show on the dashboard. The User-Agent is generic, `leadagent-demo/0.1`, so no personal info is sent to third parties.

### 6.5 Live/mock adapter selection (`integrations/__init__.py`)
This is the **adapter pattern** (also called ports and adapters). Every integration has the same interface (for example `geocode()`, `estimate()`, `sync()`, `send()`) and a `.mode` of `"live"` or `"mock"`. `Integrations.from_settings` picks live if the credentials exist, otherwise mock. `FORCE_MOCKS=true` forces mocks everywhere (used in tests). The dashboard pills show each mode, so it's always clear what's real.

Why this matters: the app **runs fully with zero keys**, and you can turn on real services **one at a time** just by adding keys to `.env`. No code changes.

### 6.6 Latency measurement
`perf_counter()` is taken at "user turn stopped" and again at "assistant turn started". The difference is reported per turn.

---

## 7. Data model (`db.py`)
- **Lead:** name, phone (E.164), email, address, state, timezone, consent, source, notes.
- **Call:** id, lead_id, mode, status (`blocked → dialing → in_progress → processing → completed / failed`), compliance checks (JSON), transcript (JSON), facts (JSON), disposition, summary (JSON), delivery (a JSON status per post-call step), recording_path, twilio_sid, timestamps.
- **Event:** call_id, ts, kind, data. An append-only log of everything.
- **DncEntry:** phone, reason, timestamp.

JSON columns keep things flexible (the transcript and facts change shape) while staying in one SQLite file. In production this would be Postgres with JSONB.

---

## 8. The demo leads (`seed.py`)
| Lead | Shows |
|---|---|
| Demo Homeowner (your phone, Phoenix) | The happy path: a real call to your phone |
| Maria Lopez | A full qualified flow (used for the dry run) |
| James Carter | **Blocked**: on the DNC list |
| Kevin Brooks | **Blocked**: no consent |
| Leilani Kahale (Honolulu) | A different timezone (the calling-window logic) |

---

## 9. Testing (40 tests, all passing)
- `test_compliance.py`: each check, timezone fallback, window edges.
- `test_integrations.py`: each live adapter against **fake HTTP (respx)**: correct URLs, headers, payloads, retry on 5xx, error handling. Also the solar math and TwiML (parsed as XML, not string-matched).
- `test_tools.py`: every tool's logic and its failure paths.
- `test_postcall.py`: the summary fallback, the delivery steps, and **retry skipping steps already done**.
- `test_server.py`: API endpoints, blocked calls, and an **end-to-end dry run**: create a call, run the conversation, and check delivery.
- `test_pipeline_wiring.py`: that the Pipecat pipeline and tools build correctly with the installed Pipecat version.

The fixtures use `force_mocks` and ignore your `.env` (`_env_file=None`), so tests never touch real services or your keys.

Run them:
```bash
uv run pytest
```

---

## 10. What happened while building it (the story)
1. **Brainstorm:** we looked at Clerk's product (outbound qualification, TCPA, CRM sync, warm transfer) and picked a solar-installer theme that uses free real APIs (NREL, OpenStreetMap). You chose **owning the pipeline with Pipecat** over hosted platforms (Vapi, Retell, Bland), because it shows deeper engineering and Clerk competes with those platforms.
2. **Design doc** → `docs/superpowers/specs/2026-12-05-lead-qualifier-voice-agent-design.md` (you approved it).
3. **Implementation plan** → `docs/superpowers/plans/2026-12-05-lead-qualifier-voice-agent.md` (8 tasks, test-first).
4. **The build**, task by task with tests: config/db/events, then compliance, integrations, tools and prompt, the voice pipeline, post-call, the server, the dashboard, and docs.
5. **Bugs found and fixed:**
   - The **NREL API moved** from `developer.nrel.gov` (no longer resolves) to `developer.nlr.gov`. We found it by testing live, switched, and verified the real numbers.
   - The **mock geocoder** matched "Columbus" as CO. Fixed with whole-word matching.
   - A TwiML test assumed double quotes but `quoteattr` uses single quotes. Fixed by parsing the XML instead.
   - **Pipecat 1.18 API changes:** `allow_interruptions` no longer exists (interruptions are on by default), so it was removed. Twilio answering-machine detection was removed to avoid connect delay.
   - **Dashboard fixes:** a "Blocked:" title, the subtitle no longer overwritten on replay, an "LLM" summary label, and the hang-up button hidden in dry runs.
6. **Verified in the real browser:** the DNC block shows the compliance checklist, and a full dry run with live geocoding and live NREL got to score 100 with all deliveries done.
7. **Committed and pushed** to GitHub (commit `512780c`). The push needed the `TanmayAgarwal123` account, because this Mac's default GitHub login is `tanmay-naia`.

**Not yet verified:** a real spoken call (it needs the Anthropic, Deepgram and Cartesia keys) and real Twilio, Resend, Slack, HubSpot and Cal.com delivery. Do one practice call before recording.

---

## 11. Design decisions to talk about in an interview
- **Own pipeline vs hosted platform:** full control over latency, prompts, tools, recording and data, with no vendor lock-in. The tradeoff is more work.
- **Cascade vs speech-to-speech:** swappable parts, a transcript, reliable tools.
- **Two models:** Haiku for real-time speed, Sonnet for post-call accuracy. The right model for each job.
- **Compliance before dialing, fail-safe:** in this business a single illegal call can cost $500–$1,500 per violation under the TCPA. Unknown timezone means don't call.
- **Tools never crash the call:** graceful degradation. The lead never hears a stack trace.
- **Idempotent, per-step retries:** no duplicate emails or CRM notes, and partial failures are recoverable.
- **Structured output by forced tool call + Pydantic:** reliable JSON for the CRM.
- **Adapters with live and mock:** runs with zero keys, tests are deterministic, and services turn on one at a time.
- **Event log:** full audit trail, a live UI, and replay.
- **Stereo recording:** per-speaker analysis later.

## 12. What you'd do next for production (good answers to "what would you improve?")
- Move SQLite to **Postgres** and in-process tasks to a **job queue** (Celery, RQ, Temporal) so post-call work survives restarts.
- **Horizontal scaling:** voice workers separate from the API, plus a sticky router for WebSockets.
- **Answering-machine detection** and a voicemail drop. **Retry cadence** for no-answers, inside the calling window.
- **SMS follow-up** (Clerk also does messaging) and a confirmation text before the survey.
- **Evaluation harness:** simulated callers (an LLM playing different lead personas) to regression-test the prompt. Track booking rate and latency percentiles (p50/p95).
- **Store recordings in S3** with signed URLs instead of serving local files, and handle consent and retention policy.
- A real **national DNC registry** check and per-state rules (some states have stricter hours).
- Auth on the dashboard, plus multi-tenancy for different clients.

## 13. How to run it (quick reference)
```bash
uv sync
cp .env.example .env
uv run python -m leadagent.server
```
Open http://localhost:8000 and click **Dry run** on Maria Lopez. Add keys to `.env` to make it real. See [SETUP.md](SETUP.md) for account setup and [DEMO_SCRIPT.md](DEMO_SCRIPT.md) for what to say in the video.
