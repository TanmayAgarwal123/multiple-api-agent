# Setup guide

You can run the whole thing **today with zero accounts**: dry runs use the live
OpenStreetMap + NREL APIs and mock the rest. Add accounts one at a time; the
header pills on the dashboard flip from `mock` to `live` as each key is added.

| Level | What works | Accounts needed |
|---|---|---|
| 0 | Dashboard, compliance gate, **Dry run** end to end | none |
| 1 | **Talk to Ava in your browser** (real voice) | Anthropic, Deepgram, Cartesia |
| 2 | **Ava calls your real phone** | + Twilio, ngrok |
| 3 | Real email / Slack / CRM / calendar delivery | + Resend, Slack, HubSpot, Cal.com |

Budget: Anthropic needs ~$5 of credit. Deepgram and Cartesia have free tiers or
starter credits. Twilio's trial gives you credit, and about $20 upgrades the
account (see 2.1). Everything else is free.

---

## 0. Run it (no accounts)

Prereqs: macOS/Linux, [uv](https://docs.astral.sh/uv/) (`curl -LsSf https://astral.sh/uv/install.sh | sh`).

```bash
git clone https://github.com/TanmayAgarwal123/multiple-api-agent.git
```

```bash
cd multiple-api-agent && uv sync && cp .env.example .env
```

```bash
uv run python -m leadagent.server
```

Open http://localhost:8000. Click **Dry run** on *Maria Lopez*. Watch the transcript, the
timeline and the result card. Mock email and Slack messages are written to `data/outbox/`.

Run the tests:

```bash
uv run pytest -q
```

## 1. Real voice in the browser

Put each key in `.env`, then restart the server.

1. **Anthropic** (the LLM): go to https://console.anthropic.com, open *API Keys*, create a key,
   and add credit under *Billing*. Set `ANTHROPIC_API_KEY=`.
2. **Deepgram** (speech-to-text): sign up at https://console.deepgram.com. New accounts get
   free credit. Create an API key and set `DEEPGRAM_API_KEY=`.
3. **Cartesia** (the voice): sign up at https://play.cartesia.ai, open *API Keys*, create a key,
   and set `CARTESIA_API_KEY=`. Optional: pick a voice in the playground and copy its id into
   `CARTESIA_VOICE_ID=`.

Restart the server. The `anthropic`, `deepgram` and `cartesia` pills turn green. Click
**Talk in browser** on *Demo Homeowner*, allow the microphone, and talk. Use headphones so
Ava doesn't hear herself.

> If *Demo Homeowner* shows **blocked** with an "outside 08:00-21:00" reason, the lead's local
> time (Phoenix) is outside legal calling hours. That's the compliance gate working. Either
> wait, or add a lead in your own timezone with `POST /api/leads`.

## 2. Ava calls your real phone

### 2.1 Twilio
1. Sign up at https://www.twilio.com/try-twilio and verify **your own mobile number**.
2. In the console, *Phone Numbers → Buy a number*: get a US number with Voice (the trial credit
   covers it).
3. Copy the **Account SID** and **Auth Token** from the console home page.
4. In `.env`:
   ```
   TWILIO_ACCOUNT_SID=AC...
   TWILIO_AUTH_TOKEN=...
   TWILIO_FROM_NUMBER=+1...      # the number you bought
   DEMO_PHONE=+1...              # your verified mobile
   TRANSFER_NUMBER=+1...         # optional: a friend's phone for the transfer demo
   ```
5. **Trial accounts** can only call verified numbers, and play a "trial account" message
   before connecting. For a clean demo video, upgrade the account (about $20 one-time).

### 2.2 ngrok (so Twilio can reach your laptop)
```bash
brew install ngrok
```
Sign up at https://dashboard.ngrok.com, copy your authtoken, then:
```bash
ngrok config add-authtoken YOUR_TOKEN
```
```bash
ngrok http 8000
```
Copy the `https://….ngrok-free.app` URL into `.env` as `PUBLIC_BASE_URL=`, then restart the server.

> `DEMO_PHONE` is only read when the database is first created. If you've already run the app,
> delete `data/` (this wipes demo call history) or add your number as a new lead.

Click **Call phone** on *Demo Homeowner*. Your phone rings, and Ava starts talking when you answer.

## 3. Real delivery

1. **Resend** (email with the recording attached): sign up at https://resend.com, create an
   API key, set `RESEND_API_KEY=`, and set `EMAIL_TO=` to **the email you signed up with**.
   Without a verified domain, Resend only delivers to your own address, which is fine for the demo.
2. **Slack**: go to https://api.slack.com/apps, *Create New App → From scratch*, pick your workspace,
   then *Incoming Webhooks → On → Add New Webhook*, choose a channel such as `#sales-alerts`, and copy
   the URL into `SLACK_WEBHOOK_URL=`.
3. **HubSpot** (CRM): create a free account at https://app.hubspot.com. Create a **private app**.
   In newer accounts it's under *Development → Legacy apps*. Give it the scopes
   `crm.objects.contacts.read` and `crm.objects.contacts.write`, then copy the token into
   `HUBSPOT_TOKEN=`.
4. **Cal.com** (site-survey booking): create a free account at https://cal.com and an event type
   (for example "Solar site survey", 60 min). Then *Settings → Developer → API keys*, create a key,
   and set `CALCOM_API_KEY=`. Set `CALCOM_EVENT_TYPE_ID=` to the event type's numeric id (in the
   URL when you edit it).
5. **NREL**: `DEMO_KEY` works but is rate limited. Get a free key at
   https://developer.nlr.gov/signup and set `NREL_API_KEY=`.

Restart the server. Every pill should now read `live`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Phone rings, then silence | `PUBLIC_BASE_URL` must be the **https** ngrok URL, and the server must be restarted after changing it. |
| "voice keys missing" | Set all three of the Anthropic, Deepgram and Cartesia keys. |
| Lead shows **blocked** | Hover the chips in the timeline. The compliance gate tells you which check failed (hours, DNC, consent). |
| Email step failed | With Resend's test sender, `EMAIL_TO` must be your Resend account email. Click **Retry failed** on the result card. |
| Echo / Ava interrupts herself in the browser | Use headphones. |
| Want a clean slate | Stop the server and `rm -rf data/`. |
