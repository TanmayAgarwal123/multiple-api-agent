"""Measure the real services. Nothing here places a call, and no key is ever printed.

    uv run python -m leadagent.measure billing   one short request; shows which Deepgram project paid for it
    uv run python -m leadagent.measure stt       Nova-3 against Flux on the same phone-quality sentences
    uv run python -m leadagent.measure delay     a scripted caller talks to Ava; shows where each reply's time goes
    uv run python -m leadagent.measure report    delay and cost of the calls already made

`billing` and `stt` need DEEPGRAM_API_KEY, `delay` also needs the Claude and Cartesia keys. All but `report`
use a few cents of credit.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from leadagent import db
from leadagent.config import Settings
from leadagent.speech_test import (
    LINES,
    RATE,
    Clip,
    computer_clips,
    computer_voice,
    key_facts_missed,
    own_voice,
    word_errors,
)

API = "https://api.deepgram.com/v1"
MODELS = ("nova-3", "flux-general-en-v1.5")
STREAMS_AT_ONCE = 8
VAD_STOP_S = 0.2  # Ava asks Nova-3 for the final words after this much silence
GIVE_UP_S = 7.0  # Flux ends a turn by itself after at most five seconds of silence


# ------------------------------------------------------------------ billing


def billing(s: Settings, owner: str = "", *, wait_s: float = 60, clip: bytes | None = None) -> int:
    """Send one short clip, then find that very request in the account it was charged to."""
    with httpx.Client(headers={"Authorization": f"Token {s.deepgram_api_key}"}, timeout=30) as http:
        if clip is None:
            clip = computer_voice("This is a short billing test for Ava.", "Samantha").tobytes()
        r = http.post(f"{API}/listen", params={"model": "nova-3", "encoding": "linear16", "sample_rate": RATE},
                      headers={"Content-Type": "application/octet-stream"}, content=clip)
        if not r.is_success:
            print(f"Deepgram refused the test request (HTTP {r.status_code}).")
            return 1
        meta = r.json()["metadata"]
        request_id = meta["request_id"]
        print(f"Sent {meta['duration']:.1f} seconds of audio. Request ID: {request_id}")

        by_hand = "Check it by hand: Deepgram console, your project, Usage, Logs, and search for the request ID."
        projects = http.get(f"{API}/projects")
        if not projects.is_success:
            print(f"This key may not read account data (HTTP {projects.status_code}). {by_hand}")
            return 2
        deadline = time.monotonic() + wait_s
        while True:
            for project in projects.json().get("projects", []):
                found = http.get(f"{API}/projects/{project['project_id']}/requests", params={"request_id": request_id})
                if found.status_code == 403:
                    print(f"This key belongs to the project “{project['name']}” but may not read its usage. {by_hand}")
                    return 2
                rows = found.json().get("requests", []) if found.is_success else []
                if any(row.get("request_id") == request_id for row in rows):
                    return _billed_to(http, project, rows[0], owner)
            if time.monotonic() > deadline:
                print(f"The request is not in the usage log yet. {by_hand}")
                return 2
            time.sleep(3)


def _billed_to(http: httpx.Client, project: dict[str, Any], row: dict[str, Any], owner: str) -> int:
    base = f"{API}/projects/{project['project_id']}"
    print(f"Billed to the project “{project['name']}” ({project['project_id']}).")
    usd = ((row.get("response") or {}).get("details") or {}).get("usd")
    if usd is not None:
        print(f"Charge: ${usd:.6f}")
    balances = http.get(f"{base}/balances")
    for b in balances.json().get("balances", []) if balances.is_success else []:
        print(f"Credit left: {b.get('amount')} {b.get('units', '')}")
    if not balances.is_success:
        print("This key may not read the credit balance; the console shows it.")
    if not owner:
        return 0
    members = http.get(f"{base}/members")
    if not members.is_success:
        print("This key may not list the project's members, so the owner is not confirmed; the console shows it.")
        return 2
    emails = {m.get("email", "").lower() for m in members.json().get("members", [])}
    belongs = owner.lower() in emails
    print("The account you named is a member of this project." if belongs
          else "WRONG PROJECT: the account you named is not a member of it. Use a key from the other project.")
    return 0 if belongs else 1


# ----------------------------------------------------------- speech-to-text


def listen_url(model: str) -> str:
    """The same options Ava uses (agent/bot.py)."""
    common = [("model", model), ("encoding", "linear16"), ("sample_rate", RATE), ("keyterm", "SunPeak"),
              ("keyterm", "solar")]
    if model.startswith("flux"):
        return "wss://api.deepgram.com/v2/listen?" + urlencode([*common, ("numerals", "true")])
    return "wss://api.deepgram.com/v1/listen?" + urlencode(
        [*common, ("language", "en-US"), ("smart_format", "true"), ("interim_results", "true")])


async def transcribe(key: str, model: str, clip: Clip) -> dict[str, Any]:
    """Stream one clip at the speed of speech. The delay runs from the end of its last word to the final text."""
    from websockets.asyncio.client import connect

    flux, end, heard = model.startswith("flux"), clip.speech_end_s, []
    done, cut_off, delay = asyncio.Event(), 0, None
    async with connect(listen_url(model), additional_headers={"Authorization": f"Token {key}"}) as ws:
        started = time.monotonic()

        async def read() -> None:
            nonlocal cut_off, delay
            async for raw in ws:
                m, at = json.loads(raw), time.monotonic() - started - end
                if flux and m.get("type") == "TurnInfo" and m.get("event") == "EndOfTurn":
                    heard.append(m.get("transcript", ""))
                    if at < 0:
                        cut_off += 1  # Ava would have started talking over the caller
                    else:
                        delay = at
                        done.set()
                elif not flux and m.get("type") == "Results" and m.get("is_final"):
                    heard.append(m["channel"]["alternatives"][0]["transcript"])
                    if m.get("from_finalize"):
                        delay = at
                        done.set()
                elif m.get("type") == "Error":
                    raise RuntimeError(f"Deepgram: {m.get('code')} {m.get('description')}")

        reader, chunk, sent, finalized = asyncio.create_task(read()), RATE // 50, 0, False
        audio = clip.audio.tobytes()
        try:
            while not done.is_set() and not reader.done() and sent / RATE < end + GIVE_UP_S:
                piece = audio[sent * 2:(sent + chunk) * 2]
                await ws.send(piece + b"\0" * (chunk * 2 - len(piece)))
                sent += chunk
                if not flux and not finalized and sent / RATE >= end + VAD_STOP_S:
                    await ws.send(json.dumps({"type": "Finalize"}))
                    finalized = True
                await asyncio.sleep(max(0, started + sent / RATE - time.monotonic()))
            if reader.done():
                reader.result()  # raises what went wrong
            await ws.send(json.dumps({"type": "CloseStream"}))
        finally:
            reader.cancel()
    return {"voice": clip.voice, "said": clip.said, "heard": " ".join(t for t in heard if t), "cut_off": cut_off,
            "delay_ms": None if delay is None else round(delay * 1000), "audio_s": round(sent / RATE, 2)}


def score(clips: list[Clip], results: list[dict[str, Any]]) -> dict[str, Any]:
    errors = [word_errors(c.said, r["heard"]) for c, r in zip(clips, results, strict=True)]
    missed = [key_facts_missed(c.keys, r["heard"]) for c, r in zip(clips, results, strict=True)]
    delays = sorted(r["delay_ms"] for r in results if r["delay_ms"] is not None)
    return {
        "sentences": len(clips),
        "word_error_rate": round(sum(e for e, _ in errors) / sum(n for _, n in errors), 4),
        "key_facts": sum(len(c.keys) for c in clips),
        "key_facts_missed": sum(map(len, missed)),
        "cut_the_caller_off": sum(r["cut_off"] for r in results),
        "no_final_text": sum(r["delay_ms"] is None for r in results),
        "delay_ms_median": round(statistics.median(delays)) if delays else None,
        "delay_ms_p90": percentile(delays, 90),
    }


def percentile(ordered: list[int], p: int) -> int | None:
    """Nearest rank."""
    return ordered[max(0, -(-len(ordered) * p // 100) - 1)] if ordered else None


async def compare(key: str, clips: list[Clip]) -> dict[str, Any]:
    slots = asyncio.Semaphore(STREAMS_AT_ONCE)

    async def one(model: str, clip: Clip) -> dict[str, Any]:
        async with slots:
            return await transcribe(key, model, clip)

    # Interleaved, so a slow minute on the network hits both models alike.
    flat = await asyncio.gather(*(one(m, c) for c in clips for m in MODELS))
    out: dict[str, Any] = {"measured_at": datetime.now(UTC).isoformat(timespec="seconds"), "models": {}}
    for i, model in enumerate(MODELS):
        results = flat[i::len(MODELS)]
        groups = {"all": range(len(clips))} | {v: [n for n, c in enumerate(clips) if c.voice == v]
                                               for v in dict.fromkeys(c.voice for c in clips)}
        out["models"][model] = {
            "scores": {g: score([clips[n] for n in ns], [results[n] for n in ns]) for g, ns in groups.items()},
            "audio_minutes": round(sum(r["audio_s"] for r in results) / 60, 2), "results": results}
    return out


def stt(s: Settings, own: Path | None, out: Path) -> int:
    clips = computer_clips() + (own_voice(own) if own else [])
    print(f"Streaming {len(clips)} sentences to each of {', '.join(MODELS)}…")
    result = asyncio.run(compare(s.deepgram_api_key, clips))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n")
    for model, r in result["models"].items():
        for group, x in r["scores"].items():
            print(f"{model:22} {group:9} wrong words {x['word_error_rate']:6.1%}   key facts missed "
                  f"{x['key_facts_missed']}/{x['key_facts']}   cut off {x['cut_the_caller_off']}   "
                  f"text after {x['delay_ms_median']} ms (p90 {x['delay_ms_p90']})")
    print("The delays are not the same thing: Flux's includes deciding that the caller has finished, Nova-3's does "
          f"not.\nCompare whole replies with `measure delay`. Every transcript: {out}")
    return 0


# -------------------------------------------------------------------- delay

CALLER = (  # answers to Ava's questions, in the order she asks them
    "Sure, go ahead.", "Yes, I own it.", "Yes, that's the right address.", "About two hundred dollars a month.",
    "It's about eight years old, with hardly any shade.", "In the next couple of months.",
    "No thanks, not today. Goodbye.",
)


def delay_summary(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    events = [e for e in events if "reply_delay_ms" in e]
    totals = sorted(e["reply_delay_ms"] for e in events)
    split = [e["parts"] for e in events if e["parts"]]
    names = dict.fromkeys(name for parts in split for name in parts)
    means = {n: round(sum(p.get(n, 0) for p in split) / len(split)) for n in names}
    return {"replies": len(totals), "median_ms": round(statistics.median(totals)) if totals else None,
            "p90_ms": percentile(totals, 90), "mean_parts_ms": dict(sorted(means.items(), key=lambda kv: -kv[1]))}


async def _one_call(
    settings: Settings, number: int, lines: list[Any]
) -> tuple[list[dict[str, Any]], dict[str, Any], list[int]]:
    from leadagent.agent.bot import run_call
    from leadagent.agent.loopback import LoopbackTransport
    from leadagent.agent.session import CallSession
    from leadagent.events import EventBus
    from leadagent.integrations import Integrations

    call_id = f"measure{number}"
    with db.write_session() as s:
        lead = db.Lead(name="Maria Lopez", phone=f"+160255501{number:02d}", address="4410 N 7th St, Phoenix, Arizona",
                       state="AZ", timezone="America/Phoenix")
        s.add(lead)
        s.flush()
        s.add(db.Call(id=call_id, lead_id=lead.id, phone=lead.phone, mode="browser",
                      status=db.CallStatus.IN_PROGRESS))
    session = CallSession(call_id=call_id, lead=lead, settings=settings, bus=EventBus(),
                          integrations=Integrations.from_settings(settings))
    line = LoopbackTransport()
    pipeline = asyncio.create_task(run_call(line, session, telephony=True))
    while session.end_call is None and not pipeline.done():
        await asyncio.sleep(0.05)
    await asyncio.sleep(1)  # the services connect
    caller = asyncio.create_task(line.call(lines))
    await asyncio.wait({pipeline, caller}, return_when=asyncio.FIRST_COMPLETED)
    caller.cancel() if pipeline.done() else None
    await pipeline
    with db.session_scope() as s:
        events = s.exec(db.select(db.Event).where(db.Event.call_id == call_id, db.Event.kind == "latency")).all()
    return [e.data for e in events], db.get_call(call_id).cost or {}, line.delays_ms


async def measure_delay(s: Settings, calls: int) -> dict[str, Any]:
    """Calls run one after another, so they do not slow each other down."""
    lines = [computer_voice(text, "Samantha") for text in CALLER]
    events, costs, heard = [], [], []
    with tempfile.TemporaryDirectory() as tmp:  # its own database: nothing here belongs in the call history
        settings = s.model_copy(update={"data_dir": Path(tmp), "force_mocks": True})
        db.init_db(settings.db_path)
        for n in range(calls):
            replies, cost, on_the_line = await _one_call(settings, n, lines)
            events += replies
            heard += on_the_line
            costs.append(cost)
    # The line is simulated, so there is no Twilio cost to report.
    usd = {k: round(statistics.mean(c.get("usd", {}).get(k, 0) for c in costs), 5)
           for k in ("deepgram", "claude", "cartesia")}
    return {"measured_at": datetime.now(UTC).isoformat(timespec="seconds"), "stt_model": s.deepgram_model,
            "calls": calls, **delay_summary(events),
            "median_ms_timed_on_the_line": round(statistics.median(heard)) if heard else None, "mean_usd_per_call": usd,
            "mean_call_seconds": round(statistics.mean(
                sum(c.get("usage", {}).get("deepgram", {}).values()) for c in costs)), "every_reply": events}


def delay(s: Settings, model: str, calls: int, out: Path) -> int:
    if model:
        s = s.model_copy(update={"deepgram_model": Settings.model_validate({"deepgram_model": model}).deepgram_model})
    result = asyncio.run(measure_delay(s, calls))
    saved = json.loads(out.read_text()) if out.exists() else []
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps([*saved, result], indent=1) + "\n")
    print_delay(result)
    print(f"Check: the caller's end of the line timed a median of {result['median_ms_timed_on_the_line']} ms")
    print(f"Cost per call without the phone line: {result['mean_usd_per_call']}\nAdded to {out}")
    return 0 if result["replies"] else 1


def print_delay(x: dict[str, Any]) -> None:
    if not x["replies"]:
        print("No replies were measured.")
        return
    print(f"{x['replies']} replies: median {x['median_ms']} ms, p90 {x['p90_ms']} ms, from the caller's last sound "
          "to Ava's first")
    for name, ms in x["mean_parts_ms"].items():
        print(f"  {name:15} {ms:5} ms on average")


# ------------------------------------------------------------------- report


def report(s: Settings) -> int:
    if not s.db_path.exists():
        print("No calls yet.")
        return 0
    db.init_db(s.db_path)
    with db.session_scope() as session:
        calls = session.exec(db.select(db.Call).where(db.Call.mode != "simulated").order_by(db.Call.created_at)).all()
        calls = [c for c in calls if c.cost]
        ids = [c.id for c in calls]
        events = session.exec(db.select(db.Event).where(db.col(db.Event.call_id).in_(ids),
                                                        db.Event.kind == "latency")).all()
    if not calls:
        print("No real calls yet: only calls that used a paid service count.")
        return 0
    print_delay(delay_summary(e.data for e in events))
    for c in calls:
        parts = "  ".join(f"{k} ${v:.4f}" for k, v in c.cost["usd"].items())
        print(f"{c.created_at:%Y-%m-%d %H:%M}  {c.mode:8} ${c.cost['total_usd']:.4f}  {parts}")
    print(f"Mean cost: ${statistics.mean(c.cost['total_usd'] for c in calls):.4f} a call")
    return 0


def main(argv: list[str] | None = None, settings: Settings | None = None) -> int:
    parser = argparse.ArgumentParser(prog="leadagent.measure", description="Measure the real services.")
    sub = parser.add_subparsers(dest="what", required=True)
    p = sub.add_parser("billing", help="which Deepgram project pays")
    p.add_argument("--owner", default="", help="the email that should be on that project; compared here, never sent")
    p = sub.add_parser("stt", help="compare the speech-to-text models")
    p.add_argument("--own-voice", type=Path, help="your recording of the test sentences")
    p.add_argument("--script", action="store_true", help="print the sentences to record")
    p.add_argument("--out", type=Path, default=Path("benchmarks/stt/results.json"))
    p = sub.add_parser("delay", help="where the time of each reply goes")
    p.add_argument("--model", default="", help="speech-to-text model; default: DEEPGRAM_MODEL")
    p.add_argument("--calls", type=int, default=2)
    p.add_argument("--out", type=Path, default=Path("benchmarks/delay/results.json"))
    sub.add_parser("report", help="delay and cost of the calls already made")
    args = parser.parse_args(argv)
    s = settings or Settings()

    if args.what == "stt" and args.script:
        print("Read these aloud into one recording (Voice Memos). Pause two seconds after each line.\n")
        print("\n".join(f"{i:2}. {said}" for i, (said, _) in enumerate(LINES, 1)))
        return 0
    if args.what == "report":
        return report(s)
    needed = {"DEEPGRAM_API_KEY": s.deepgram_api_key}
    if args.what == "delay":
        needed |= {"AWS_BEARER_TOKEN_BEDROCK (or ANTHROPIC_API_KEY)": s.claude_ready, "CARTESIA_API_KEY": s.cartesia_api_key}
    if missing := [name for name, there in needed.items() if not there]:
        print(f"Not set in .env: {', '.join(missing)}. Nothing was sent.")
        return 1
    try:
        if args.what == "billing":
            return billing(s, args.owner)
        if args.what == "stt":
            return stt(s, args.own_voice, args.out)
        return delay(s, args.model, args.calls, args.out)
    except httpx.HTTPError as e:
        print(f"Could not reach Deepgram ({type(e).__name__}).")
        return 1


if __name__ == "__main__":
    sys.exit(main())
