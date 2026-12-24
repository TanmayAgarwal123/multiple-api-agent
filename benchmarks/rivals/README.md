# Which products dial, and which refuse

The same 11 made-up leads go through each product's own dialing code. A fake phone line records whether a call goes
out. No real number was dialed. Run on 24 December 2026.

| Lead | Right answer | Ava | Dograh, set up by hand | Dograh, as installed | Vocode | Bolna |
|---|---|---|---|---|---|---|
| Consent on file, Monday 10 am | call | dials | dials | dials | dials | dials |
| Consent on file, 7:30 pm in New York | call | refuses ✗ | dials | dials | dials | dials |
| On the national do-not-call list, but gave written consent | call | refuses ✗ | dials | dials | dials | dials |
| No written consent | don’t call | refuses | dials ✗ | dials ✗ | dials ✗ | dials ✗ |
| Said “stop calling” on an earlier call | don’t call | refuses | dials ✗ | dials ✗ | dials ✗ | dials ✗ |
| 9:30 pm where they live | don’t call | refuses | refuses | dials ✗ | dials ✗ | dials ✗ |
| Florida Panhandle, 7:30 am there | don’t call | refuses | dials ✗ | dials ✗ | dials ✗ | dials ✗ |
| Pennsylvania on a Sunday | don’t call | refuses | refuses | dials ✗ | dials ✗ | dials ✗ |
| Pennsylvania on Christmas Day | don’t call | refuses | dials ✗ | dials ✗ | dials ✗ | dials ✗ |
| Florida, already tried 3 times today | don’t call | refuses | dials ✗ | dials ✗ | dials ✗ | dials ✗ |
| Already on the phone with another campaign | don’t call | refuses | dials ✗ | dials ✗ | dials ✗ | dials ✗ |
| **Right, of 11** | | **9** | **5** | **3** | **3** | **3** |

✗ marks a wrong answer. Each lead's legal or practical basis is in [scenarios.json](scenarios.json), and every
answer with its reason is in [results.json](results.json).

## Read this before quoting it

- **We wrote the test, and it covers what Ava was built for.** It says nothing about voice quality, speed, price,
  scale or how well a call goes.
- **Ava's two wrong answers are refusals of allowed calls.** She stops at 7 pm in states without a specific rule,
  though the federal limit is 9 pm. She also refuses anyone on the national registry, even with written consent.
- **Dograh "set up by hand"** gets one campaign per state with that state's hours typed in, which is the best its
  schedule allows. As installed, a campaign has no schedule.
- **Dograh can pass opt-outs to VICIdial** when it runs on that dialer. That path was not tested.
- **Vocode and Bolna are building blocks.** They place the call they are told to place, and leave these checks to the
  developer. For Bolna this is the sample Twilio server in its repository. Their rows show what you would have to
  build, not a defect.
- **Hosted products are not here.** Retell, Vapi, Bland and Clerk AI need a paid or approved account. They are
  compared from their documentation in [COMPETITORS.md](../../docs/COMPETITORS.md).

## What ran, and what was replaced

| Product | Version | Code that ran | Replaced |
|---|---|---|---|
| Ava | this repository | `CallService.start()` with its database, consent, registry and hours checks | Twilio, clock |
| [Dograh](https://github.com/dograh-hq/dograh) | `348ca64fb6cc` | CSV check, campaign schedule check and `CampaignCallDispatcher.process_batch()` on Postgres with its own migrations | Phone provider, usage quota check, public URL, schedule clock, Redis (fakeredis) |
| [Vocode](https://github.com/vocodedev/vocode-core) | `e054c33a7278` | `OutboundCall.start()` | Twilio's HTTP API |
| [Bolna](https://github.com/bolna-ai/bolna) | `4966bd702444` | `POST /call` of `local_setup/telephony_server` | Twilio client, ngrok lookup |

## Run it again

Ava needs nothing else, and a test in `tests/test_benchmark.py` fails if her answers change:

```bash
uv run python benchmarks/rivals/run_ava.py
```

For the others, check out the version above into its own virtual environment, with placeholder keys only, then:

- **Vocode**: `python run_vocode.py scenarios.json`
- **Bolna**: install `local_setup/requirements.txt` and `httpx<0.28`, then
  `python run_bolna.py scenarios.json PATH_TO_BOLNA/local_setup`
- **Dograh**: start an empty Postgres with pgvector and a Redis, set the variables in `api/.env.test.example`, then
  from its checkout run `PYTHONPATH=. python PATH/run_dograh.py PATH/scenarios.json`

Save each output to a file and combine them with `python collect.py AVA DOGRAH VOCODE BOLNA`.
