# Calling rules and evidence

What the software checks before it dials, where each rule comes from, and what it does not cover. These are
configurable safeguards, not legal advice. They have been tested with mocks and frozen clocks, not on live calls.

## The gate

`CallService.start` runs every check before every attempt, including retries and callbacks. A call is placed only if
every enforced check passes. Missing data is a failure.

| Check | Passes when |
| --- | --- |
| `consent` | The newest consent record for this number and seller is express written consent with its text, source, capture time, AI-voice disclosure and not-a-condition-of-purchase statement, and is not revoked |
| `dnc` | The number is not on the internal do-not-call list |
| `national_dnc` | A registry file at most 31 days old covers the area code, and the number is not in it |
| `phone_format` | The number is valid E.164 |
| `location` | The state is known, and the stored timezone (if any) is used in that state |
| `calling_window` | The local time is permitted in every timezone the lead may be in |
| `frequency_cap` | Fewer than 3 phone attempts to this number in the last 24 hours, across all leads and campaigns |
| `in_flight` | No other call to this number is in progress |
| `crm_suppression` | The CRM status is not in `CRM_BLOCK_STATUSES`; if a live lookup failed, phone calls are blocked |

Browser and simulated calls place no telephone call. For them `national_dnc`, `calling_window` and `frequency_cap` are
shown as advisory. The other checks still block.

Every result has a `policy_version`: a hash of the rule tables and the settings the gate uses.

### Settings

- `DNC_REGISTRY_POLICY` is `required` by default. `optional` is a **demo setting** for calling your own phone: with no
  file loaded the check shows as NOT CHECKED and does not block. A listed number, a stale file or an uncovered area code
  still blocks.
- `CALLING_WINDOW_START` and `CALLING_WINDOW_END` can narrow the hours below, never widen them.
- `MAX_ATTEMPTS_24H` can lower the cap of 3, never raise it.

## Calling hours

Always inside the federal 08:00-21:00 (47 CFR 64.1200(c)(1)). All rows were checked on 2026-12-23. "Statute" means the
text of the law was read; "secondary" means a law-firm article or a vendor's table, which can be wrong.

| State | Hours | Sunday | Federal holidays | Source |
| --- | --- | --- | --- | --- |
| FL | 08:00-20:00 | same | allowed | Statute: [501.616](https://www.flsenate.gov/Laws/Statutes/2026/501.616) |
| WA | 08:00-20:00 | same | allowed | Statute: [RCW 80.36.390](https://app.leg.wa.gov/RCW/default.aspx?cite=80.36.390) |
| MD | 08:00-20:00 | same | allowed | Statute: [Com. Law 14-4502](https://mgaleg.maryland.gov/2026RS/Statute_Web/gcl/14-4502.pdf) |
| OK | 08:00-20:00 | same | allowed | Statute: [2022 enrolled bill HB 3168](https://oklegislature.gov/cf_pdf/2021-22%20ENR/hB/HB3168%20ENR.PDF), not a current code |
| TX | 09:00-21:00 | 12:00-21:00 | allowed | Statute: [Bus. and Com. Code 301.051](https://texas.public.law/statutes/tex._bus._and_com._code_section_301.051) |
| PA | 09:00-19:00 | none | none | Secondary: [law-firm article](https://www.consumerfinancialserviceslawmonitor.com/2026/09/pennsylvania-strengthens-telemarketing-protections/) |
| AL, LA | 08:00-20:00 | none | none | Secondary: [vendor table](https://www.trellus.ai/calling-laws) |
| MS | 08:00-20:00 | none | allowed | Secondary: same table |
| CT | 09:00-20:00 | same | allowed | Secondary: same table |
| RI | 10:00-17:00 | none | none | Secondary: same table, which gives 09:00-18:00 on weekdays and 10:00-17:00 on Saturdays. The code uses the Saturday hours every day, stricter than the source |
| All others, including VA and DC | 09:00-19:00 | none | none | Our strict default, not a researched rule |

- In a state with two timezones the call must be permitted in both.
- If the phone's area code belongs to another state, the hours of both states apply in the timezones of both. People keep
  their numbers when they move, so the mismatch alone does not block, but it shortens the calling day. The area-code table is hand-written and may miss a new overlay.
- If a number arrives again with a different state, or several leads share it, every state on record counts in the same
  way. An unknown state among them blocks the number.
- Federal holidays and their observed days are computed locally.

## Consent and opt-outs

- Consent records are never edited. A correction is a new record, and only the newest one for a number and seller
  counts. Consent belongs to a phone number, so changing a lead's number leaves the lead without consent.
- One function, `suppression.suppress`, handles every opt-out. It covers all leads with that number: do-not-call entry,
  revoked consent and cancelled campaign items, in one transaction.
- Taking a number off the list needs written consent for this seller captured after the opt-out, and a reason. A consent
  record that was captured before the opt-out but arrives later is stored as revoked. If you opt out with your
  own `DEMO_PHONE`, that applies to you too: record new consent on the evidence page, then choose "Allow again".
- The demo leads have records marked `demo_fixture`. They are not anyone's consent.

## Registry file

Load the file you downloaded from the FTC on `/static/ops.html` or with `POST /api/registry` (`file`, `area_codes`,
`downloaded_on`). Without an upload the API reads `DNC_REGISTRY_PATH`. The format is one number per line, `6025550142` or
`602,5550142`. A file with an unreadable line, or without any number for a declared area code, is rejected as a whole and
the previous one stays active. The FTC's own download has not been tested here.

## Campaigns and intake

- Attempts fall on day 0, 1, 3 and 7 by default, at different local hours. A block that waiting can fix moves the item
  without using an attempt. A permanent block ends it and shows why.
- A callback outside permitted hours moves to the next permitted time, and both times are kept. Only phone calls lead to
  callbacks. A callback without a time is not queued for you.
- CSV columns are in `examples/leads.csv`. It is a template: consent text starting with "EXAMPLE DATA" is refused, so its
  rows are stored but not queued until you put in the text a person really agreed to. `consent_captured_at` needs a UTC offset.
- `POST /api/intake/{campaign_id}` takes JSON with `event_id`, `name`, `phone`, `email`, `address`, `state` and `consent`
  (`text`, `source_url`, `captured_at`, `ai_voice_disclosed`, `not_condition_of_purchase`). Send the Unix time in
  `X-Intake-Timestamp`, and in `X-Intake-Signature` the hex HMAC-SHA256, keyed with `INTAKE_SECRET`, of the timestamp, a
  dot and the raw body.

## Audit log and evidence file

Consent, suppression, gate decisions, dials, disclosures and results go into an append-only log. Each entry's hash covers
the entry before it, and database triggers reject changes. Check it with:

```
uv run python -m leadagent.audit verify
```

It exits with 1 and names the first broken entry. **Limit:** this detects edits and gaps, but someone with full access to
the database could rebuild the whole chain, or cut off its end. Every export prints the head hash. Store it somewhere else
to be able to detect that.

`GET /api/calls/{id}/evidence?format=json|html` exports one call: the consent record used, the gate decision, other dials
in the 24 hours before, disclosure, transcript, opt-outs, result, recording hash and chain status. It also compares the
stored consent record and transcript with the hashes the log took when they were written, and shows CHANGED if they differ.

## Not covered

- State-only holidays, emergency-declaration limits, state do-not-call lists, the reassigned-numbers database and
  litigator lists.
- State registration, bonding and caller-ID rules.
- California: AB 2905 may require a natural-voice announcement before an AI voice. Get counsel before calling California.
- The rules above change. Check them again before you rely on them.
