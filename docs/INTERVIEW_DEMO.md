# Two-minute interview demo

For a live interview or screen share. The longer video script is [DEMO_SCRIPT.md](DEMO_SCRIPT.md).

## Before the interview

1. Voice keys are in `.env` and `uv run python -m leadagent.keys --check` is happy.
2. Measure on the machine you will use, then fill in the two blanks in part 4:

   ```bash
   uv run python -m leadagent.measure delay
   ```

3. Start the server, sign in to the dashboard, and make one warm-up call. The first call after a start is slower.
4. Wear headphones, so Ava does not hear herself.
5. Open two tabs: the dashboard and the GitHub repo.

**Talk in browser** is the safe choice: it needs no phone line and works at any hour. If you call your own
phone instead, it must be between 9 am and 7 pm Phoenix time, not on a Sunday or a federal holiday, and at most 3 times
in 24 hours. The gate blocks everything else, on purpose.

## The script

**1. What it is (0:00 to 0:15).** Dashboard on screen.

> "This is Ava. She calls people who asked about solar, qualifies them and books a site survey. I built the voice pipeline
> myself: Deepgram listens, Claude decides, Cartesia speaks."

**2. The call she refuses (0:15 to 0:35).** Click **Call phone** on **Kevin Brooks**.

> "First, a call she won't make. Kevin's number came from a purchased list and there is no consent on file, so it is
> blocked before anything dials. Hours, do-not-call and consent are checked in code. The model has no say in it."

**3. The live call (0:35 to 1:30).** Click **Talk in browser** on **Demo Homeowner**. Let her finish the opening: recording
only starts once the notice has been heard.

| You say | What to point at |
|---|---|
| "Sure, go ahead." | "Recording started" |
| "Yes, I own the house." | |
| "It's 2231 East Camelback Road, Phoenix." | The address lookup |
| "About two hundred dollars a month." | The solar estimate, which she then says out loud |
| Interrupt her: "Sorry, please stop calling me." | She stops, says a fixed goodbye and hangs up |

> "That last part didn't rely on the model either. Code heard the opt-out, ended the call and blocked the number."

The number really is blocked afterwards. For another run, end with "I have to go, goodbye" instead, or start with a new
`data/` folder.

**4. The numbers (1:30 to 1:50).** Point at **Reply delay** and **Cost**, and hover over them.

> "Every reply is timed from my last word to her first one, and split by service, so I know what to fix. The median here
> is ____ milliseconds. Each call also logs what it cost: about ____ cents."

Say only numbers you measured. If you have none yet, say: "It measures both on every call", and point.

**5. Close (1:50 to 2:00).**

> "Behind it is a test harness with a model that misbehaves on purpose, 500 random calls at a time. The rules have to hold
> anyway. I'm happy to open any part of the code."

## If something fails

- **No sound, or the network is bad:** click **Dry run** on *Maria Lopez*. It plays the whole flow with no accounts. Say
  that it is scripted.
- **She is slow once:** keep going, then hover over **Reply delay** to show which service it was.

## Questions to expect

- **"Where does the delay come from?"** Hover over the metric and read the split. The measure is taken in the server, so
  the phone network comes on top.
- **"Why not a speech-to-speech model?"** Text in the middle is what lets code check every line for an opt-out and keep
  evidence.
- **"Which speech-to-text model, and why?"** Both Nova-3 and Flux run behind one setting, and
  `leadagent.measure stt` compares them on the same sentences. Quote your own result.
- **"What is not done?"** The README has a list, [Not tested live](../README.md#not-tested-live). Offer it before they ask.
