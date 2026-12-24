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

Open http://localhost:8000. The dashboard asks for the **access token**. With `API_TOKEN` blank, the
server creates one on the first start and saves it to `data/api_token`, readable only by you. The startup
line in the terminal names the file. Print it with:

```bash
cat data/api_token
```

You stay signed in for 7 days in that browser. Scripts send `Authorization: Bearer <token>` instead.

Click **Dry run** on *Maria Lopez*. Watch the transcript, the timeline and the result card. Mock email
and Slack messages are written to `data/outbox/`.

Run the tests, and the harness that plays a misbehaving model against the call rules:

```bash
uv run pytest -q
```

```bash
uv run python -m leadagent.evals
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

> A lead may show **phone blocked** because of the hour. Browser calls and dry runs still work then, because they
> place no phone call: the hours, attempt limit and registry checks are only advisory for them. Missing consent and
> the do-not-call list block every mode.

### The do-not-call registry setting (read this before calling anyone)

`.env.example` contains `DNC_REGISTRY_POLICY=optional`. **This is a demo setting.** It lets you call your own
phone without a national do-not-call registry file; the gate then shows that check as *advisory* and says it was
not checked. The default without that line is `required`: no loaded registry file, no call.

Remove the line before you call anyone but yourself. Passing the gate is not legal advice and does not
make a call lawful; ask a lawyer about your own use. The rules and their sources are in
[COMPLIANCE.md](COMPLIANCE.md).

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

The dashboard is now reachable from the internet, so the access token is what protects your leads, your
recordings and your Twilio balance. Keep it private. If you set `API_TOKEN` yourself, make it long and random
(`openssl rand -hex 32`; the server refuses to start with fewer than 24 characters): sign-in cookies and the recording links in emails are signed with it. Changing it
signs everyone out and breaks links already sent.

Leave `HOST` at its default (`127.0.0.1`). ngrok runs on the same machine and still reaches the server.
With an `https` `PUBLIC_BASE_URL` the sign-in cookie is only sent over https. If the browser does not stay
signed in on http://localhost:8000, open the ngrok URL instead.

*Demo Homeowner* uses `DEMO_PHONE`. You can set or change it at any time: restart the server and the lead gets
the new number, together with a consent record marked as a **demo fixture**. That fixture stands for your own
consent to call yourself. Real leads need a real consent record.

Click **Call phone** on *Demo Homeowner*. Your phone rings, and Ava starts talking when you answer. The gate
allows 3 attempts to a number in 24 hours, so leave one for the take you want to keep.

**If you demo the opt-out** ("stop calling me", or the 9 key), your number is blocked for real. To call it again,
open **Campaigns and evidence**, record new written consent for the lead, then enter the number and a reason under
**Do-not-call list** and click **Allow again**.

Phone calls to this lead are only allowed Monday to Saturday, 9:00 to 19:00 Phoenix time, and not on federal
holidays. Those are the hours the gate uses for a state it has no specific rule for. If your number has another state's
area code, that state's hours and timezone apply as well, so the window is shorter. The reason is shown on the lead card.

> The phone path is covered by automated tests with a fake phone network. It has not been exercised on a live
> call yet. Make a practice call before you rely on it.

### 2.3 Adding leads
`POST /api/leads` takes a name, phone and contact details. A number that already has a lead is refused. It does not accept consent or a timezone: a lead added
this way stays blocked until written consent is recorded for it. Campaigns, consent records and the evidence file
for each call are under **Campaigns and evidence** in the dashboard header.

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
| The dashboard asks for a token | Use `API_TOKEN` from `.env`, or the contents of `data/api_token` if that is blank. |
| "Too many attempts" | Ten wrong tokens in a minute lock sign-in. Wait a minute. |
| Lead shows **blocked** | Hover the chips in the timeline. The compliance gate tells you which check failed (hours, DNC, consent, registry file, attempts today). |
| "no national registry file is loaded" | See [the registry setting](#the-do-not-call-registry-setting-read-this-before-calling-anyone). |
| Twilio callbacks get 403 | `PUBLIC_BASE_URL` must be exactly the URL Twilio calls, and `TWILIO_AUTH_TOKEN` must belong to the same account. |
| "delivery unknown" on a step | The server stopped while sending. Check whether it arrived, then click **Retry failed** if it did not. |
| Email step failed | With Resend's test sender, `EMAIL_TO` must be your Resend account email. Click **Retry failed** on the result card. |
| Echo / Ava interrupts herself in the browser | Use headphones. |
| Want a clean slate | Stop the server and `rm -rf data/`. This also deletes recordings, consent records, the do-not-call list, the audit log and the generated access token. Never do it once you have called real people. |
