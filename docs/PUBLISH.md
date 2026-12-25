# Publishing the site with a live Ava

**https://ava-voice-agent.netlify.app** is a static page plus one Netlify function, `/api/live`. The function holds the
keys and runs a real conversation: Deepgram listens, Claude on Amazon Bedrock thinks, Deepgram speaks. Without keys the
button *Talk to the real AI* stays hidden, and the scripted call still works.

It is not the Python agent. Netlify cannot run that one, which needs a Python server with open audio connections. The
function uses the same prompt, tool list, opt-out phrases and booking rules, exported from the Python code by
`scripts/export_live_agent.py`; a test fails if they drift apart. It places no phone calls.

## Two places for keys

| | Where the keys go | Which |
|---|---|---|
| **The public site** | Netlify's environment variables | Deepgram, Amazon Bedrock |
| **The full agent on your computer** | `.env`, which git ignores | The same two and Cartesia; Twilio for phone calls. See [SETUP.md](SETUP.md) |

Never put a key in `site/`, in `netlify.toml`, in a commit or in a chat. Make **separate keys** for the two places, so
you can delete one without breaking the other.

## 1. Deepgram key

1. Sign in at https://console.deepgram.com and pick the project that has your credit.
2. Open **Settings → API Keys → Create a New API Key**. Name it `netlify`. The key is shown once.

## 2. Amazon Bedrock key

1. Sign in at https://console.aws.amazon.com/bedrock and choose the region **US East (N. Virginia)**, `us-east-1`.
2. Open **API keys → Long-term API keys → Generate long-term API keys**. Choose an expiry after your interviews, then
   **Generate**. A short-term key lasts 12 hours at most, so the site would stop working.
3. Give it the right permission. Select the key, choose **Manage in IAM Console → Permissions → Add permissions**, and
   attach **AmazonBedrockMantleInferenceAccess**. The policy a new key comes with does not appear to cover this.
4. Your AWS account needs a valid payment method.
5. **Access to the model.** Anthropic's documentation lists Claude Haiku 5.5 on Bedrock as needing access, not as open to
   everyone. If Bedrock refuses it, set `ANTHROPIC_CALL_MODEL` to `claude-haiku-4-5`, which is listed as open.
6. Set a spending alert: https://console.aws.amazon.com/cost-management/ → **Budgets → Create budget → Use a template →
   Monthly cost budget**.

## 3. Put them in Netlify

1. Open https://app.netlify.com/projects/ava-voice-agent → **Project configuration → Environment variables → Add a
   variable → Add a single variable**.
2. Add each of these, and tick **Contains secret values** for the keys:

| Name | Value |
|---|---|
| `DEEPGRAM_API_KEY` | the key from step 1 |
| `AWS_BEARER_TOKEN_BEDROCK` | the key from step 2 |
| `NREL_API_KEY` | optional, free at https://developer.nlr.gov/signup. The shared demo key is easily used up |
| `BEDROCK_REGION` | only if the key is not from `us-east-1` |
| `ANTHROPIC_CALL_MODEL` | only to use another Claude model |
| `LIVE_CALLS_PER_DAY` | optional, 20 if absent. `0` switches the live call off |

3. Deploy again. Variables only reach the function with a new deploy:

```bash
npm install && npx netlify-cli deploy --prod --site ava-voice-agent
```

## What protects the keys and the bill

- **The keys never leave the function.** The browser sends an answer and gets words and sound back, not even a
  temporary token. Errors shown or logged contain no key and no provider reply.
- **Limits, checked on the server.** 3 calls a day per visitor, 20 a day in total, 6 minutes and 30 answers per call, 14
  seconds and 640 KB per answer, 600 characters per spoken line, 40 requests a minute per address.
- **Nothing can be replayed.** The call's state is signed and each answer works once, so a visitor cannot change the
  prompt, reopen a finished call or send one answer many times.
- **Only this page may call it.** That stops other websites, not a determined script; the limits stop the script.
- **Little is stored.** Netlify keeps counters and a scrambled form of each visitor's address, deleted once they are more
  than a day old and the next day's calls begin. The recording stays in the browser.

These limits cap the damage; they are not a spending limit at Deepgram or AWS. Keep the budget alert.

**If a key leaks,** delete it first and ask questions later. Deepgram: **Settings → API Keys**. Bedrock: **API keys**, select
it, **Actions → Delete**. Then make a new one, change it in Netlify and deploy.

## Changing it

```bash
uv run python scripts/export_live_agent.py
```

```bash
npm test
```

Run the first after changing the prompt, tools or opt-out phrases. Netlify's free plan has 300 credits and a production
deploy costs 15, so group your changes.
