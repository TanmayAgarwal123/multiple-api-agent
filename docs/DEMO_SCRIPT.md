# Demo video script (about 4.5 minutes)

**Who it's for:** a founder who sells AI voice agents for lead qualification. In the first 30
seconds they should see that you understand their product. After that, show that you can
build the hard parts yourself: real-time voice, tool calling, compliance, and delivery.

## Before you hit record

- [ ] Every pill in the dashboard header says `live` (see [SETUP.md](SETUP.md)). At minimum you
      need the voice keys plus Twilio. Mock delivery still works, but real email and Slack
      look much better.
- [ ] `DEMO_PHONE` is set, and `DNC_REGISTRY_POLICY=optional` is in `.env` (a demo setting for calling your own
      phone; see SETUP.md).
- [ ] Fresh state: only if you have never called real people, stop the server, `rm -rf data/`, start it again.
      This creates a new access token.
- [ ] Signed in to the dashboard **before** recording, so the token is never on screen.
- [ ] No more than one practice call: the gate allows 3 attempts to a number in 24 hours.
- [ ] *Demo Homeowner* shows **callable**. Record between 9 AM and 7 PM Phoenix time, not on a Sunday or a federal
      holiday. The gate blocks phone calls to this lead at any other time.
- [ ] Open tabs: dashboard · your email inbox · Slack channel · HubSpot contacts · the GitHub repo.
- [ ] Phone **on speaker**, next to your mic, so the video captures both voices. Quiet room.
- [ ] Recorder: Loom, OBS or QuickTime screen recording, with the mic on.
- [ ] Do one practice call first. The first call after a server start loads the turn-detection
      model and takes a second longer.

---

## Scene 1: Hook (0:00 to 0:25), dashboard on screen

> "Hi, I'm Tanmay. Clerk's agents call leads the moment they come in, qualify them, and book
> the meeting. I wanted to show you I can build that, so I built a small version from scratch.
> Ava is an outbound voice agent for a solar installer. During the call she uses real APIs to
> check the address, quote real solar savings, and book a site survey. After the call, the
> recording, transcript and a lead score land in email, Slack and the CRM automatically."

## Scene 2: Architecture (0:25 to 0:50), README diagram on screen

> "No managed voice platform. It's my own pipeline on Pipecat. Twilio streams the call audio
> to my server. Deepgram transcribes, Claude Haiku runs the conversation and calls tools,
> Cartesia speaks. Silero handles turn-taking, so you can interrupt her. Every step goes to an
> event bus, and that drives this dashboard."

## Scene 3: Compliance first (0:50 to 1:20)

Click **Call phone** on **James Carter**.

> "Before any dial there's a compliance gate, the same idea as Clerk's TCPA layer. James asked
> not to be called, so the do-not-call check fails and the number is never dialed. You can see
> the full checklist, and the decision goes into an audit log."

Click **Call phone** on **Kevin Brooks**.

> "Kevin came from a purchased list with no consent on file. Blocked too. It also checks
> calling hours in the lead's own timezone, and how often we've already tried. One check here says advisory:
> I haven't loaded the national registry file, because I'm only calling myself."

## Scene 4: The live call (1:20 to 3:10)

Click **Call phone** on **Demo Homeowner**, answer your phone, and keep the dashboard visible.
Say your lines naturally. Ava's lines will vary a little; these are what to expect.

| # | Ava (expected) | You say | Point at on screen |
|---|---|---|---|
| 1 | "Hi …, this is Ava, an AI assistant with an artificial voice… This call is recorded. To opt out… Is now a good time for two minutes?" (fixed words, not written by the model; let her finish) | "Yeah, sure, go ahead." | "Disclosure spoken", then "Recording started" |
| 2 | "Do you own your home?" | **Interrupt her mid-sentence:** "Sorry, quick question first: is this going to cost me anything?" | The interrupted bubble (barge-in) |
| 3 | Answers briefly (the survey is free, no obligation), then asks again whether you own the home | "Got it. Yes, I own the home." | |
| 4 | Asks to confirm the address | "It's 2231 East Camelback Road, Phoenix, Arizona." | **Geocode → OpenStreetMap**, "in service area" |
| 5 | "What's your average monthly electric bill?" | "About two hundred dollars, more in summer." | **NREL PVWatts**, real savings number she then says out loud |
| 6 | Quotes "about $X a year with a Y kilowatt system" | "Oh nice. Do I get a tax credit for that?" | Off-script question |
| 7 | Brief, honest answer; says the survey covers exact numbers; asks about the roof | "Roof is about eight years old, not much shade." | |
| 8 | Asks your timeline | "Hoping to do it in the next couple of months." | |
| 9 | Offers two survey slots | "The second one works." | **Cal.com** slots, then the booking |
| 10 | Confirms the time, says goodbye, hangs up | (let her hang up) | "End call", recording saved |

While she's talking, point at the **Response start** metric:
> "That's the time from the detected end of my turn to the start of her reply, measured on every turn. What I hear
> on the phone is a bit longer, because detecting the end of a turn and the network come on top."

## Scene 5: Delivery (3:10 to 3:50)

Stay on the dashboard while the post-call steps tick to green.

> "When the call ends, a post-call pipeline runs. Claude Sonnet writes the summary and scores
> the lead, then it syncs HubSpot, emails the recording, and alerts Slack. Each step saves its own
> status, so if one fails, retry only re-runs that step."

Then click through quickly:
1. **Email inbox**: open the email, show the score, the summary table, and the **WAV attachment**.
2. **Slack**: the alert with score, facts and a recording link.
3. **HubSpot**: the contact, with lead status *Open Deal* and the call note.
4. Back on the dashboard, press play on the recording for about 3 seconds.
   > "It's a stereo recording: the lead on the left channel, the agent on the right, which is
   > handy for QA."

**Then show the evidence (10 seconds):** open **Campaigns and evidence** and download the evidence file for this call.
   > "If anyone asks why we called this person, here is the answer: the consent, every check, the disclosure and the
   > transcript, in a log that shows if someone edited it."

## Scene 6: Code (3:50 to 4:30), editor on screen

Show each file for about 6 seconds:
- `agent/tools.py`: "Every tool is a plain async function. `run_tool` adds timing, events and
  error containment. If an API goes down, Ava says a specialist will follow up and keeps going."
- `compliance.py`: "All checks run every time, so you get an audit trail, not just a yes or no."
- `agent/bot.py`: "The whole real-time pipeline is in this one file."
- `calls.py`: "One place starts and ends every call. If the server crashes in the middle, the restart finishes the
  call and delivers it once."
- `postcall.py`: "Each delivery step tracks its own status."
- Terminal: `uv run python -m leadagent.evals` (about 20 seconds; start it before you talk):
  > "This is the part I'm proudest of. It swaps the AI for one that misbehaves: it ignores opt-outs, books twice and
  > claims transfers that never happened. After every named scenario and 500 random runs, nine rules still have to hold."

## Scene 7: Close (4:30 to 4:50)

> "To scale this to a thousand concurrent calls, I'd move the event bus to Redis, run pipeline
> workers behind the dialer queue, replay real transcripts through the harness on every
> prompt change, and add SMS follow-up. That's the kind of thing I'd love to build at Clerk.
> Thanks for watching."

---

## Optional extra takes (great as 15-second inserts)

- **Opt-out (do this one last):** call *Demo Homeowner* again and say "Please take me off your list", or press 9.
  A fixed goodbye plays and the call ends; this does not depend on the model. Click **Call phone** again and it's
  now **blocked** by DNC. It is meant to be permanent: your number stays blocked until you start with a new `data/`.
- **Ask for a human:** say "Can I talk to a real person?" She runs `transfer_to_human` and Twilio
  rings `TRANSFER_NUMBER`. The advisor hears who is waiting and presses 1 to take the call. If nobody does, the lead
  is told someone will call back.
- **Out of area:** give an Ohio address. She politely ends the call as `not_qualified`.
- **Before you have keys:** the **Dry run** button plays the same flow with a scripted lead (real
  geocode and NREL calls). It's useful for a rough cut, but use a real call for the final video.

## If something goes wrong while recording

- Ava talks over you: you're on speaker too close to the mic. Lower the volume or move the phone.
- Long pause after you speak: check the latency metric. Much more than on other turns usually means a cold
  start, so do a warm-up call first.
- A delivery step is red: click **Retry failed** on camera. That actually demos the retry design.
