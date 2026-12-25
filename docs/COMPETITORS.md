# How this compares

Checked on 23 and 24 December 2026: 50 products, all named below, from funded platforms to small open-source projects. Three open-source ones were installed and run (next section). The rest comes from public pages: nobody here bought or phoned those products. "Not found" means it was not on the pages read, not that the product lacks it. Vendor numbers are vendor claims. Prices change, so follow the links.

## Tested: who dials and who refuses

We put the same 11 made-up leads through the real dialing code of four products, with a fake phone line. The method,
versions and every answer are in [benchmarks/rivals](../benchmarks/rivals/README.md).

| Product | Right answers |
|---|---|
| Ava | 9 of 11 |
| Dograh, one campaign per state with its hours typed in | 5 of 11 |
| Dograh, as installed | 3 of 11 |
| Vocode (a library, checks left to you) | 3 of 11 |
| Bolna sample server (checks left to you) | 3 of 11 |

Ava's two mistakes were refusing calls she could have made: 7:30 pm in New York, and a person on the national registry
who had given written consent. We wrote this test and it covers only the decision to dial, so it is not a ranking of
the products. Retell, Vapi, Bland and Clerk AI could not be tested without accounts.

## From their documentation


This project does not beat funded platforms on breadth, scale, certifications or proven call volume. It aims at one narrow thing they leave to the customer: **refusing to place a call it cannot justify, and keeping the evidence for each call it does place.**

| | What their own docs say | This project |
|---|---|---|
| Consent | Retell [does not verify it](https://docs.retellai.com/dialer/compliance-checks.md); Vapi [asks the customer to check](https://docs.vapi.ai/outbound-campaigns/scheduling-and-lifecycle.md) | Needs a stored written-consent record for that phone and seller before every dial |
| Legal calling hours | Retell does not enforce them, and infers the time zone from the area code | Per-state hours, checked in every time zone the state uses, before every dial |
| Unknown results | Retell lets an unknown screening result pass | Unknown means no call |
| Retries and callbacks | Retell re-checks its internal opt-out list on each attempt, not the registry snapshots | The whole gate runs again on each attempt |
| Open-source option | Dograh's [campaign docs](https://docs.dograh.com/core-concepts/campaigns.md) show no consent or do-not-call check, and none ran before dialing in our test. On VICIdial it can pass opt-outs on | Built in and on by default |

Other vendors, including Clerk AI, Convoso and Drips, say they handle calling compliance. Their public pages do not explain the mechanism in enough detail to compare, so this table makes no claim about them.

Vapi's pre-dial webhook does let a customer build a similar gate. The difference is that here it is the default, and there is no other way to dial.

## Where rivals are better

- **Breadth.** Retell, Vapi, Bland and LiveKit have visual builders, many models and carriers, SDKs, analytics and evaluation tools maintained by whole teams.
- **Voicemail and call screening.** LiveKit, Vapi, Decagon and Dograh handle both. Here, voicemail detection is new and has never run on a live call.
- **Follow-up channels.** Clerk AI, Verse.ai, Regal and Thoughtly follow up by text and email. This project only calls.
- **Certifications.** SOC 2, HIPAA agreements, uptime promises and support need a company behind them.
- **Real results.** This project has no live-call conversion figures and no measured delay or cost yet, so it claims none.
- **Community.** Dograh has about 6,450 GitHub stars and a far larger feature set.

## Voice-agent platforms

| Product | Strong at | Limits found | Public price |
|---|---|---|---|
| [Retell AI](https://www.retellai.com/pricing) | Built-in dialer: 4 attempts, callbacks, do-not-call and litigator screening, warm transfer | Consent and legal hours left to the customer | $0.07–0.44/min |
| [Vapi](https://vapi.ai/pricing) | Evaluations, monitoring, voicemail detection, pre-dial webhook | Consent and quiet hours left to the customer | $0.05/min plus providers |
| [Bland AI](https://docs.bland.ai/platform/billing) | Large-volume calling, testing before release | Minimum charge per outbound attempt | $0.11–0.14/min |
| [ElevenLabs Agents](https://elevenlabs.io/pricing/agents) | Voices, batch calling | Model and carrier cost extra | $0.08/min over quota |
| [LiveKit](https://livekit.com/pricing.md) | Open framework, voicemail and screening detection, simulations | No ready-made campaign dialer or do-not-call gate found | $0–500+/month plus usage |
| [Pipecat](https://docs.pipecat.ai/llms.txt) | The framework this project is built on; voicemail detector, evaluations | A framework: no dialer or compliance gate in its docs index | Open source |
| [Synthflow](https://synthflow.ai/pricing) | Managed enterprise setup, simulations | No self-serve plan | Not public |
| [Telnyx](https://telnyx.com/pricing/voice-ai-agents) | Owns the phone network | Model cost extra | From $0.05/min |
| [Cartesia Managed Agents](https://cartesia.ai/pricing) | Batches of up to 5,000 with retries | $0.03 rate stated only through 31 December 2026 | $0.03/min plus model |
| [Twilio ConversationRelay](https://www.twilio.com/en-us/products/conversational-ai/pricing) | Native Twilio calling | Dialer features not researched | $0.07/min plus voice and model |
| [Dograh](https://github.com/dograh-hq/dograh) | Closest open-source rival: campaigns, retries, voicemail, many carriers | See the first table | Free to self-host |

Also looked at, in less depth: Deepgram Voice Agent, OpenAI Realtime, Ultravox, SignalWire, Millis AI, [Bolna](https://github.com/bolna-ai/bolna) and [Vocode](https://github.com/vocodedev/vocode-core) (both READMEs ask for maintainers).

## Outbound calling and lead qualification

| Product | Strong at | Limits found | Public price |
|---|---|---|---|
| [Clerk AI](https://clerk.ai/) | Calls new leads within seconds (their claim), voice plus messaging, transfer to a licensed person | States that it is TCPA compliant; how do-not-call lists are handled is not described on the pages read | Free tier, then from $149/month |
| [11x](https://www.11x.ai/products/julian/pricing) | Two-way CRM sync, live transfer | High entry price, 3 calls at once on the Growth plan | Voice from $5,333/month |
| [Verse.ai](https://verse.ai/) | Follow-up over months by text, email and voice | Consent and do-not-call handling not specified on the home page | Not public |
| [Thoughtly](https://www.thoughtly.com/pricing) | Text and voice, 200+ integrations, sells to solar | No public price | Not public |
| [Regal](https://www.regal.ai/pricing) | Contact-centre depth, call scoring | Built for large volume | Not public |
| [Structurely / 21X](https://www.21xai.com/pricing) | Low usage rates, live transfer | No CRM sync on the smallest plan | From $0.07/min |

Also looked at: Convoso, Conversica, Drips, Setter AI, Goodcall, Smith.ai and Nooks. Air AI is a warning: the [FTC announced a settlement](https://ftc.gov/news-events/news/press-releases/2026/03/air-ai-its-owners-will-be-banned-marketing-business-opportunities-settle-ftc-charges-company-misled) in March 2026 over its marketing claims.

## Solar and home services

| Product | What it does | Solar phone qualification |
|---|---|---|
| [Wave Sales](https://www.pv-magazine.com/2026/08/17/from-lead-gen-to-pto-how-one-ai-platform-is-streamlining-solar-sales-and-operations/) | Qualifies solar web leads and transfers to reps | Yes; the closest match, known from one trade article |
| [Aurora Solar](https://aurorasolar.com/) | Roof design and proposals, far deeper than this project's estimate | Not a phone agent |
| [Enerflo](https://prnewswire.com/news-releases/in-a-solar-industry-first-enerflo-announces-digital-welcome-calls-with-callpilot-301576210.html) | Solar CRM; voice used for welcome calls after the sale | Not found |
| [Avoca](https://www.avoca.ai/), [Netic](https://www.netic.ai/), [ServiceTitan](https://help.servicetitan.com/docs/ai-voice-agent-for-basic-phones-and-phones-pro-faq.md) | Book jobs for home-service companies | Not found |

Also looked at: Sameday AI, Hatch and Broccoli AI.

## Enterprise agents and testing tools

Sierra, Decagon, PolyAI, Parloa and Replicant sell to large contact centres and are not realistic targets for this project. Coval, Cekura, Roark and Hamming test how well an agent behaves. The test harness here asks a different question: do the rules still hold when the model misbehaves?

## What could not be confirmed

- Published latency rankings. The only figures found come from [a page by one of the ranked vendors](https://telnyx.com/resources/voice-ai-agents-compared-latency.md), and the benchmark repository it cites was not reachable.
- Funding and customer numbers for most small companies.
- How any rival handles an opt-out during a real call.
