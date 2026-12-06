# Demo video script (about 4.5 minutes)

**Who it's for:** a founder who sells AI voice agents for lead qualification. In the first 30
seconds they should see that you understand their product. After that, show that you can
build the hard parts yourself: real-time voice, tool calling, compliance, and delivery.

## Before you hit record

- [ ] Every pill in the dashboard header says `live` (see [SETUP.md](SETUP.md)). At minimum you
      need the voice keys plus Twilio. Mock delivery still works, but real email and Slack
      look much better.
- [ ] Fresh state: stop the server, `rm -rf data/`, then start it again (`DEMO_PHONE` set).
- [ ] *Demo Homeowner* shows **callable**. Record between 8 AM and 9 PM Phoenix time.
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
> the full checklist."

Click **Call phone** on **Kevin Brooks**.

> "Kevin came from a purchased list with no consent on file. Blocked too. It also checks
> calling hours in the lead's own timezone."

## Scene 4: The live call (1:20 to 3:10)

Click **Call phone** on **Demo Homeowner**, answer your phone, and keep the dashboard visible.
Say your lines naturally. Ava's lines will vary a little; these are what to expect.

| # | Ava (expected) | You say | Point at on screen |
|---|---|---|---|
| 1 | "Hi, this is Ava, an AI assistant from SunPeak Solar… call is recorded… have two minutes?" | "Yeah, sure, go ahead." | Discloses AI + recording |
| 2 | "Do you own your home?" | **Interrupt her mid-sentence:** "Sorry, quick question first: is this going to cost me anything?" | The interrupted bubble (barge-in) |
| 3 | Answers briefly (the survey is free, no obligation), then asks again whether you own the home | "Got it. Yes, I own the home." | |
| 4 | Asks to confirm the address | "It's 2231 East Camelback Road, Phoenix, Arizona." | **Geocode → OpenStreetMap**, "in service area" |
| 5 | "What's your average monthly electric bill?" | "About two hundred dollars, more in summer." | **NREL PVWatts**, real savings number she then says out loud |
| 6 | Quotes "about $X a year with a Y kilowatt system" | "Oh nice. Do I get a tax credit for that?" | Off-script question |
| 7 | Brief, honest answer; says the survey covers exact numbers; asks about the roof | "Roof is about eight years old, not much shade." | |
| 8 | Asks your timeline | "Hoping to do it in the next couple of months." | |
| 9 | Offers two survey slots | "The second one works." | **Cal.com** slots, then the booking |
| 10 | Confirms the time, says goodbye, hangs up | (let her hang up) | "End call", recording saved |

While she's talking, point at the **Voice-to-voice** latency metric:
> "That's the time from when I stop talking to when she starts. It's measured live, every turn."

## Scene 5: Delivery (3:10 to 3:50)

Stay on the dashboard while the post-call steps tick to green.

> "When the call ends, a post-call pipeline runs. Claude Sonnet writes the summary and scores
> the lead, then it syncs HubSpot, emails the recording, and alerts Slack. Each step is
> idempotent, so if one fails, retry only re-runs that step."

Then click through quickly:
1. **Email inbox**: open the email, show the score, the summary table, and the **WAV attachment**.
2. **Slack**: the alert with score, facts and a recording link.
3. **HubSpot**: the contact, with lead status *Open Deal* and the call note.
4. Back on the dashboard, press play on the recording for about 3 seconds.
   > "It's a stereo recording: the lead on the left channel, the agent on the right, which is
   > handy for QA."

## Scene 6: Code (3:50 to 4:30), editor on screen

Show each file for about 6 seconds:
- `agent/tools.py`: "Every tool is a plain async function. `run_tool` adds timing, events and
  error containment. If an API goes down, Ava says a specialist will follow up and keeps going."
- `compliance.py`: "All checks run every time, so you get an audit trail, not just a yes or no."
- `agent/bot.py`: "The whole real-time pipeline is about 150 lines."
- `postcall.py`: "Each delivery step tracks its own status."
- Terminal: `uv run pytest -q`: "40 tests. Every integration has a mock, so CI needs no keys."

## Scene 7: Close (4:30 to 4:50)

> "To scale this to a thousand concurrent calls, I'd move the event bus to Redis, run pipeline
> workers behind a dialer queue, add an eval harness that replays real transcripts on every
> prompt change, and add SMS follow-up. That's the kind of thing I'd love to build at Clerk.
> Thanks for watching."

---

## Optional extra takes (great as 15-second inserts)

- **Opt-out:** call *Demo Homeowner* again and say "Please take me off your list." Ava apologizes,
  runs `add_to_dnc` and hangs up. Click **Call phone** again and it's now **blocked** by DNC.
- **Ask for a human:** say "Can I talk to a real person?" She runs `transfer_to_human` and Twilio
  bridges the call to `TRANSFER_NUMBER`.
- **Out of area:** give an Ohio address. She politely ends the call as `not_qualified`.
- **Before you have keys:** the **Dry run** button plays the same flow with a scripted lead (real
  geocode and NREL calls). It's useful for a rough cut, but use a real call for the final video.

## If something goes wrong while recording

- Ava talks over you: you're on speaker too close to the mic. Lower the volume or move the phone.
- Long pause after you speak: check the latency metric. Over about 1500 ms usually means a cold
  start, so do a warm-up call first.
- A delivery step is red: click **Retry failed** on camera. That actually demos the retry design.
