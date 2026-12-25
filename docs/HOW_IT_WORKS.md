# How it works: a complete guide to this project

Read this to understand every part of the project well enough to explain it, defend the choices, and extend it. It covers what we built, why it is built that way, how each piece works down to the algorithms, and what happened while building it.

---

## 1. What we built, in one paragraph

**SunPeak Voice Agent** is an outbound lead-qualification voice agent for a made-up residential solar company. When a lead fills out a "get a solar quote" form, a sales team wants someone to call them fast, find out whether they are a real prospect, and book an in-home survey. Our AI agent, **Ava**, does that call:

- Before dialing, a gate checks consent, do-not-call lists, calling hours and more. Passing it is not legal advice.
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
**Voice-to-voice latency** is the time from when the person stops talking to when they hear the agent. Humans expect about 500–800 ms. Above roughly 1.5 s it feels robotic. Every part of the design chases this number:
- **Streaming everywhere:** STT sends partial words while you speak. The LLM streams tokens. TTS starts speaking the first sentence before the LLM has finished the second.
- **A fast model for the live call:** Haiku is used during the call. The slower, smarter Sonnet is used *after* the call, where latency doesn't matter.
- **Prompt caching** (`enable_prompt_caching=True`): the long system prompt is cached by Anthropic, so each turn processes fewer fresh tokens and responds faster.
- **Short replies:** the prompt caps replies at about 30 words.
- **Filler phrases:** "Let me pull that up" is spoken while a tool runs, so silence never feels dead.
- **We measure it:** the dashboard shows *Reply delay* for every turn, from the lead's last sound to Ava's first one. Hover over it to see the split: waiting to be sure the lead has finished, Deepgram, Claude, tools, Cartesia (`agent/metrics.py`). It is measured in the server, so the phone network's delay comes on top. A very short answer such as "yes" may show only the total.
- **We can compare:** `leadagent.measure delay` has a scripted caller talk to the real services, so a change can be tested before and after.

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
| STT | **Deepgram Nova-3** | Low latency, accurate on phone audio, supports *keyterms* (we boost "SunPeak" and "solar"). `DEEPGRAM_MODEL=flux-general-en-v1.5` switches to Flux, which also decides when the lead has finished, in place of Silero and the local turn model. |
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
│   │   verify_address · record_answers · estimate_savings · check_availability  │              │
│   │   book_appointment · decline_recording                                     │              │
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
  security.py          access token, sign-in cookie, signed links, Twilio signatures
  calls.py             CallService: starts, ends and recovers every call
  compliance.py        the pre-dial gate; state_rules.py holds the calling hours per state
  consent.py, suppression.py, registry.py   consent records, opt-outs, national registry file
  audit.py, evidence.py                     hash-chained log, one evidence file per call
  campaign.py, intake.py                    call queue with retries, signed lead webhook, CSV
  compliance_api.py, campaign_api.py, voice_api.py   their endpoints
  optout.py            finds "stop calling me" in what the lead said, without the model
  seed.py              5 demo leads, each showing a different scenario
  server.py            FastAPI app: REST, WebSockets, WebRTC, Twilio
  agent/
    session.py         CallSession: per-call state (transcript, facts, disposition)
    prompt.py          Ava's system prompt
    disclosure.py      the fixed opening and goodbye, and whether they were heard in full
    recording.py       the WAV file, and the rule for when recording may run
    tools.py           the tools + error containment + Pipecat adapter
    bot.py             the real-time voice pipeline + recording
  integrations/        base.py (HTTP + retry), geo, solar, calendar, crm, notify, telephony
  summarize.py         Claude structured summary + rule-based fallback
  postcall.py          summary → CRM → email → Slack, retryable per step
  simulate.py          scripted "dry run" conversation using the real tools
  evals/               test harness: a misbehaving model, lead and network (see section 9)
  static/              dashboard (index.html, app.js) and campaign page (ops.html, ops.js)
tests/                 run with `uv run pytest`
```

---

## 5. The life of one call, step by step

### Step 1: You click a button on the dashboard
The dashboard sends `POST /api/calls {lead_id, mode}`. The mode is `browser` (talk through your mic), `phone` (Twilio dials a real number) or `simulated` (the dry run).

### Step 2: The compliance gate runs (`compliance.py`)
Before anything is dialed, nine checks run. They **always all run, with no short-circuit**, so the dashboard can show the full checklist:
1. **Consent:** is there a stored consent record for this number and this seller, with its text, source and date, that has not been revoked?
2. **DNC:** is the phone number on the internal do-not-call list?
3. **Phone format:** is it valid **E.164**? The regex `^\+[1-9]\d{7,14}$` means a plus sign, a country code that doesn't start with 0, and 8–15 digits.
4. **Calling window:** is it inside the allowed hours, in **every timezone the lead's state uses**? The outer limit is 8:00 to 21:00 (TCPA). `state_rules.py` narrows it per state. A state without a row there gets a cautious default: 9:00 to 19:00, no Sundays, no federal holidays. If the location is unknown, **block**. It fails safe: when unsure, don't call.
5. **Location:** is the lead's state known, so the right hours apply?
6. **National registry:** is the number absent from the registry file you loaded? Without a file this blocks, unless `DNC_REGISTRY_POLICY=optional` (a demo setting for calling your own phone). It then shows as advisory.
7. **Frequency:** fewer than 3 attempts to this number in the last 24 hours?
8. **In flight:** is no other call to this number running?
9. **CRM status:** does the CRM have no status that rules calls out? If the CRM can't be reached, a phone call is blocked.

Browser calls and dry runs place no phone call, so checks 4, 6 and 7 are only advisory for them.

`allowed = all(enforced checks passed)`. The decision, the call row and an audit entry are written in one database transaction, and a unique index allows only one running call per number, so two clicks at the same moment cannot dial twice. If blocked, the call is saved with status `blocked` and the reason, and it is **never dialed**. That's why "James Carter" (on DNC) and "Kevin Brooks" (no consent) are in the seed data: they show the gate working.

### Step 3: Pre-dial CRM lookup
The gate needs the lead's CRM status, so this lookup runs just before it and shows up first in the timeline.

### Step 4: The call connects
- **Browser mode:** the browser creates a WebRTC "offer" (an SDP description of its audio), sends it to `POST /api/offer`, and gets an "answer". Audio then flows peer-to-peer between your browser and the server.
- **Phone mode:** we ask Twilio to call the lead. We give Twilio **TwiML** (Twilio's XML) that says "when they answer, `<Connect><Stream>` the audio to our WebSocket `/ws/twilio`", and we pass our `call_id` and a single-use random token as custom parameters. The server accepts the stream only if the token, the call and Twilio's call SID all match. Twilio sends 8 kHz μ-law audio as base64 in JSON messages, and Pipecat's `TwilioFrameSerializer` converts it both ways. Public reachability comes from **ngrok** (a tunnel from a public URL to your laptop).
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

**Kick-off:** when the client connects, Ava speaks a **fixed** opening: who she is, that she is an AI with an artificial voice, that the call is recorded, and how to opt out. The model does not write it. If the lead interrupts, it is said once more. **Recording starts only after the whole text was heard.**

**Sample rates:** 8000 Hz for phone (phone audio is narrowband), 16000 Hz for browser.

**Event hooks** turn pipeline activity into dashboard events:
- `on_user_turn_stopped` → log the lead's line
- `on_latency_breakdown` → emit `latency` with the total and its parts
- `on_assistant_turn_stopped` → log Ava's line, including whether she was interrupted
- `on_audio_data` → append to the WAV file during the call; `recording_saved` follows at the end
- `on_client_disconnected` → stop recording and cancel the pipeline

### Step 6: Ava follows the prompt (`agent/prompt.py`)
The system prompt is built for each call and includes the lead's name, address, **local time**, and notes. Its key design points:
- **Disclosure already done:** the opening is fixed text (see Step 5), so the prompt starts after it.
- **A clear flow:** opening, then one qualifying question at a time (homeowner, address, bill, roof, timeline), then offer slots, book, and close.
- **An explicit qualification rule:** homeowner + in service area + bill ≥ $75/mo + roof not heavily shaded.
- **Voice-specific rules:** short turns, no markdown or lists (TTS would read the symbols), numbers said the way a person says them, and a filler phrase before slow tools.
- **Guardrails:** never invent prices or give tax or legal advice; honestly say yes if asked "are you a robot?"; never ask for an SSN or payment details; if a tool fails, don't mention technical errors.
- **Escape routes:** "talk to a person" leads to `transfer_to_human`, and "stop calling me" ends the call. That one does not rely on the prompt: the server searches every line the lead says for opt-out phrases, listens for the 9 key, and checks the transcript again after the call.

### Step 7: Tools run (`agent/tools.py`)
| Tool | What it does |
|---|---|
| `verify_address` | Geocodes the address with Nominatim, then checks the state against `SERVICE_STATES`. Saves `in_service_area`. |
| `estimate_savings` | Gets the site's solar yield from NREL, sizes the system, and returns kW, yearly savings and offset %. There is no multi-year figure, because it would need assumptions about future prices. |
| `check_availability` | Gets up to 4 open slots, turned into speakable text ("Tuesday, December 8 at 2:00 PM") **in the lead's timezone**. |
| `book_appointment` | Books by `slot_id`, an index into the slots just offered, so the LLM can't make up a time. Refuses until every qualification answer is known. The intent is saved before the calendar is asked, so if the reply is lost or the server dies, sales is told to check the calendar. |
| `record_answers` | Stores what the lead said about ownership, roof, shade and timeline. |
| `transfer_to_human` | On a phone call, tells Twilio to ring an advisor, who hears who is waiting and must press 1. Until then the two are not connected, so an advisor's voicemail can't swallow the lead. |
| `add_to_dnc` | Puts the number on the do-not-call list and revokes its consent, so the gate blocks future calls. |
| `decline_recording` | Stops the recording and deletes the audio. |
| `end_call` | Records the disposition (`qualified`, `not_qualified`, `callback`, `dnc_request`, `transferred`) and hangs up. |

**Three important engineering patterns here:**
1. **Tools are plain async functions** `(session, args) -> dict`, separate from Pipecat. That makes them unit-testable without audio. `build_tools` wraps them as Pipecat `FunctionSchema`s.
2. **Error containment (`run_tool`):** a tool **never crashes the call**. API failures and even code bugs become `{"ok": false, "error": ...}`. Claude gets that result and, as the prompt tells it, says "a specialist will follow up with that detail" and carries on. Every tool emits `tool_started`, then `tool_finished` or `tool_failed`, with **timing in ms**, which the dashboard shows.
3. **Clean hang-up:** for the ending tools (`end_call`, `transfer_to_human`), we return the result with `run_llm=False`, so Claude doesn't speak again. Then we push an `EndWorkerFrame` **downstream**. Because frames are processed in order, the goodbye sentence already queued for TTS finishes playing *before* the end frame arrives, so Ava never gets cut off mid-goodbye.

### Step 8: The call ends and its data is saved
`CallService.finish` (`calls.py`) runs once per call, however it ended: the agent hung up, the lead hung up, the pipeline crashed, or you pressed **Hang up**. It writes the transcript, the facts the tools collected, the disposition and the recording path to the `Call` row, and ends the phone leg.

Two more fields say what happened: `status` is where the call is in its life, `outcome` is how it ended (`answered`, `busy`, `no_answer`, `voicemail`, `interrupted`, ...). A call nobody answered gets the status `no_answer`: the CRM is updated, but no email or Slack message is sent.

**If the server dies during a call,** the next start finds the unfinished row, rebuilds the transcript from the event log, ends the phone call, and delivers with the outcome `interrupted`. **If a transfer is still ringing** when the conversation ends, delivery waits for the result, at most two minutes. **Hang up** also works while the advisor's phone rings: the lead's line is ended and a callback is noted. If the lead opts out while the advisor's phone rings, the line is ended and the advisor cannot pick up. The number counts as busy until the lead's own phone line has ended, not just until Ava has left.

### Step 9: The post-call pipeline runs (`postcall.py`)
Four steps in order: **summary → CRM → email → Slack.**
- **Summary (`summarize.py`):** sends the transcript, lead and facts to **Claude Sonnet** using **structured output**: the request carries a JSON schema generated from a Pydantic model (`ModelSummary`), so the answer is JSON with fixed fields: summary, qualified, score 0–100, homeowner, bill, roof, timeline, objections, sentiment and next_action. We then validate it with Pydantic. (An earlier version forced a tool call; the current models answer that with an error.)
  - The scoring rubric is in the prompt: 80–100 booked and clearly qualified, 50–79 qualified but not booked, 20–49 weak fit, 0–19 not a fit or a DNC request.
  - **Fallback:** if there's no key, or Claude fails, a **rule-based** summary runs instead. It's deterministic: a base score by disposition (qualified 70, transferred 65, callback 40, not_qualified 15, dnc 0), +20 if booked, +10 if the bill is ≥ $150, capped at 100. Delivery never blocks on the LLM.
- **CRM:** HubSpot search by email or phone, then update or create the contact, set `hs_lead_status` from the disposition, and attach a note with the summary and recording link.
- **Email:** an HTML email (summary, facts table, full transcript) via Resend, with the **WAV attached** (base64-encoded). Links to the recording are signed and expire after 7 days. This is the "send the recording" part of the assignment.
- **Slack:** a Block Kit card with the score, facts and a "Play recording" link.

**Idempotency, a key design idea:** each step saves its own status (`running`, then `ok`, `failed` or `skipped`) on the call. Running `process_call` again **skips steps that are already `ok`**, and a lock per call stops two runs from overlapping. So if Slack fails, "Retry failed" re-runs only Slack.

The hard case is a crash in the middle of sending: did it arrive or not? The email carries an idempotency key, so Resend drops a repeat, and that step just runs again. The key lives for 24 hours. After that, an email that may have gone out is not sent again until a person has seen the warning and retries once more. HubSpot notes and Slack have no such key. Those steps become `failed` with "delivery unknown", and only a person can repeat them. The price of never sending twice by itself is that someone has to look.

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
This is timezone conversion (`zoneinfo`) and an hour-range check per state, with fail-safe blocking when unsure. See Step 2.

### 6.3 Mock geocoder matching
It matches full state names first, then two-letter codes **only as whole words**. This was a real bug: "Columbus" contains "CO" and matched Colorado. The fix uses whole-word matching.

### 6.4 HTTP retry (`integrations/base.py`)
Every outside call has a **6 s timeout (3 s to connect)** and at most **one retry**. If nothing was sent (the connection failed), it always retries. After a timeout or a 5xx error the server may have acted on the request, so only requests that are safe to repeat are retried: reads, searches, updates, and the email with its key. It does **not** retry on 4xx, because a bad request won't fix itself. Errors become `IntegrationError(service, message)`, which is safe to show on the dashboard. The User-Agent is generic, `leadagent-demo/0.1`, so no personal info is sent to third parties.

### 6.5 Live/mock adapter selection (`integrations/__init__.py`)
This is the **adapter pattern** (also called ports and adapters). Every integration has the same interface (for example `geocode()`, `estimate()`, `sync()`, `send()`) and a `.mode` of `"live"` or `"mock"`. `Integrations.from_settings` picks live if the credentials exist, otherwise mock. `FORCE_MOCKS=true` forces mocks everywhere (used in tests). The dashboard pills show each mode, so it's always clear what's real.

Why this matters: the app **runs fully with zero keys**, and you can turn on real services **one at a time** just by adding keys to `.env`. No code changes.

### 6.6 Latency measurement
`perf_counter()` is taken at "user turn stopped" and again at "assistant turn started". The difference is reported per turn. "User turn stopped" already includes the wait that decides the lead has finished, so what the caller experiences is longer.

### 6.7 Access control (`security.py`)
With ngrok running, the server is on the internet, so every route needs credentials unless it is listed as public (the empty dashboard page, `/healthz`, sign-in):
- **You:** the access token, as `Authorization: Bearer` or through the sign-in form, which sets an HttpOnly cookie for 7 days. Requests from localhost get no exception, because ngrok's requests also come from localhost. Ten wrong tokens in a minute lock sign-in.
- **The live event stream:** the same, plus a check that the page asking is ours (`Origin`).
- **Twilio:** its request signature, checked against `PUBLIC_BASE_URL`. This can only be off together with `FORCE_MOCKS=true`.
- **The call's audio stream:** the single-use token from Step 4.
- **Recording links in emails:** an HMAC signature over the call id and expiry time.
- **The lead webhook:** its own HMAC signature.

A test walks every route of the app and fails if a new one answers without credentials.

---

## 7. Data model (`db.py`)
- **Lead:** name, phone (E.164), email, address, state, timezone, source, notes. Consent is a table of its own; the old `consent` flag alone no longer allows a call.
- **Call:** id, lead_id, mode, status (`dialing → in_progress → processing → completed / failed / no_answer`, or `blocked`), outcome, compliance checks (JSON), transcript (JSON), facts (JSON), disposition, summary (JSON), delivery (a JSON status per post-call step), recording_path, twilio_sid, timestamps.
- **Event:** call_id, ts, kind, data. An append-only log of everything.
- **DncEntry:** phone, reason, timestamp.
- **Consent records, registry numbers, campaigns with their queue, and the audit log** have their own tables, next to the code that uses them. Each audit entry contains the hash of the one before it, which makes later edits visible.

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

## 9. Testing
- `test_security.py`: every route without credentials, sign-in, signed links, Twilio signatures, the audio stream.
- `test_calls.py`: the call lifecycle with a fake phone network: ten simultaneous starts dial once, busy, voicemail, transfer, hang-up.
- `test_recovery.py`: what a restart does with calls that were interrupted, and that nothing is delivered twice.
- `test_compliance.py`: each check, timezone fallback, window edges.
- `test_integrations.py`: each live adapter against **fake HTTP (respx)**: correct URLs, headers, payloads, retry on 5xx, error handling. Also the solar math and TwiML (parsed as XML, not string-matched).
- `test_tools.py`: every tool's logic and its failure paths.
- `test_postcall.py`: the summary fallback, the delivery steps, and **retry skipping steps already done**.
- `test_server.py`: API endpoints, blocked calls, and an **end-to-end dry run**: create a call, run the conversation, and check delivery.
- `test_evals.py`: the harness below, and proof that it notices each missing guard.
- `test_pipeline_wiring.py`: that the Pipecat pipeline and tools build correctly with the installed Pipecat version.

The fixtures use `force_mocks` and ignore your `.env` (`_env_file=None`), so tests never touch real services or your keys.

Run them:
```bash
uv run pytest
```

### The harness (`src/leadagent/evals/`)
```bash
uv run python -m leadagent.evals
```
Unit tests check one case each. The harness asks whether the rules survive everything going wrong together. It runs the real `CallService`, gate, tools, opt-out detector, post-call delivery, campaign runner and audit log, and replaces only what is outside:
- **`simloop.py`**: an asyncio event loop on simulated time. When everything is waiting, the clock jumps, so a two-minute timeout takes no time and a seed always gives the same events.
- **`world.py`**: people, the phone network, the other services, faults (refused, lost reply, slow, hanging) and server crashes. It keeps its own record of what really happened, with its own hand-written calling rules.
- **`policies.py`**: the model's side (a script, or random tool calls with bad arguments) and the lead's side (talks, interrupts, opts out, hangs up).
- **`invariants.py`**: nine rules, judged from the world's record and not from what the app says about itself.
- **`scenarios.py`, `fuzz.py`**: the named cases, and the random ones made from a seed.

If a run breaks a rule, it prints the seed, the events and the command to replay it. `test_evals.py` switches off one guard at a time and checks that the harness names the right rule. One test puts back the first version's `end_call`, which stored "do not call" as a label and suppressed nothing, and the harness catches it.

What it does not cover: speech, the Pipecat pipeline, Twilio's signature check, and how good the conversation is. `--live` has real Claude models play both sides in text (it needs a key and costs money; not run yet).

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

The security, lifecycle, consent, opt-out and campaign parts were added after that. They are covered by automated tests only.

**Not yet verified:** a real spoken call (it needs the Anthropic, Deepgram and Cartesia keys) and real Twilio, Resend, Slack, HubSpot and Cal.com delivery. Do one practice call before recording.

---

## 11. Design decisions to talk about in an interview
- **Own pipeline vs hosted platform:** full control over latency, prompts, tools, recording and data, with no vendor lock-in. The tradeoff is more work.
- **Cascade vs speech-to-speech:** swappable parts, a transcript, reliable tools.
- **Two models:** Haiku for real-time speed, Sonnet for post-call accuracy. The right model for each job.
- **Compliance before dialing, fail-safe:** in this business a single illegal call can cost $500–$1,500 per violation under the TCPA. Unknown location means don't call. The gate records what it checked; it does not certify that a call is legal. Rules and sources: [COMPLIANCE.md](COMPLIANCE.md).
- **One owner for the call lifecycle:** every start, end, crash and late callback goes through `CallService`, so a call is dialed once and finished once.
- **Tools never crash the call:** graceful degradation. The lead never hears a stack trace.
- **Per-step retries:** partial failures are recoverable, and when it is unknown whether a message went out, a person decides.
- **Structured output + Pydantic:** reliable JSON for the CRM.
- **Testing the rules, not the model:** a prompt can fail, so the harness assumes it does and checks that the code still holds.
- **Adapters with live and mock:** runs with zero keys, tests are deterministic, and services turn on one at a time.
- **Event log:** full audit trail, a live UI, and replay.
- **Stereo recording:** per-speaker analysis later.

## 12. What you'd do next for production (good answers to "what would you improve?")
- **More than one server process.** Running calls, locks and sign-in limits live in memory, so run exactly one. Scaling out means **Postgres** instead of SQLite and a **job queue** (Celery, RQ, Temporal) instead of in-process tasks.
- **Horizontal scaling:** voice workers separate from the API, plus a sticky router for WebSockets.
- **SMS follow-up** (Clerk also does messaging) and a confirmation text before the survey.
- **Conversation quality:** run `--live` on every prompt change with more lead personas, and track booking rate and latency percentiles (p50/p95) on real calls.
- **Store recordings in S3** instead of serving local files, with a retention policy.
- Automatic downloads of the national registry file, and a legal review of the state rules.
- User accounts with roles instead of one shared token, plus multi-tenancy for different clients.

## 13. How to run it (quick reference)
```bash
uv sync
cp .env.example .env
uv run python -m leadagent.server
```
Open http://localhost:8000, enter the token from `data/api_token`, and click **Dry run** on Maria Lopez. Add keys to `.env` to make it real. See [SETUP.md](SETUP.md) for account setup and [DEMO_SCRIPT.md](DEMO_SCRIPT.md) for what to say in the video.
