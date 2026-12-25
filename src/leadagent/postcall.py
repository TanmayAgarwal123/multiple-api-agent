"""Post-call pipeline: summarize -> CRM -> email (with recording) -> Slack.

Each step records its own status on the call and is written as `running` before it starts:
  ok       done; never repeated
  failed   retried from the dashboard
  skipped  not wanted, because nobody answered
A `running` step found at the start of a run was cut off by a crash. The summary and the email (which
has an idempotency key) are simply run again. CRM and Slack may already have been delivered, and so may an
email whose key has expired, so they become `failed` with `in_doubt` set and only a manual retry repeats them.
"""

from __future__ import annotations

import asyncio
import html
from datetime import timedelta
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import httpx
from loguru import logger

from leadagent import costs, db
from leadagent.config import Settings
from leadagent.db import CallOutcome, CallStatus, Clock, utcnow
from leadagent.events import EventBus
from leadagent.integrations import Integrations
from leadagent.integrations.base import IntegrationError
from leadagent.security import signed_recording_url
from leadagent.summarize import CallSummary, summarize

STEPS = ("summary", "crm", "email", "slack")
UNANSWERED = (CallOutcome.NO_ANSWER, CallOutcome.BUSY, CallOutcome.FAILED, CallOutcome.VOICEMAIL)
NOT_REPEATABLE = ("crm", "slack")
IDEMPOTENCY_KEY_LIFE = timedelta(hours=24)  # Resend forgets keys after this

_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def email_key(call_id: str) -> str:
    """The same for every attempt, so the provider sends one email per call."""
    return f"{call_id}-email"


def _refused(e: Exception) -> bool:
    """The provider turned the request down, or never received it."""
    return isinstance(e, IntegrationError) and str(e).removeprefix(f"{e.service}: ").startswith(("HTTP 4", "Connect"))


async def process_call(
    call_id: str,
    settings: Settings,
    integrations: Integrations,
    bus: EventBus,
    *,
    clock: Clock = utcnow,
    manual: bool = False,
) -> dict[str, Any]:
    """Run every step that is not done yet. Concurrent runs for one call take turns, so each step runs once."""
    lock = _locks.setdefault(call_id, asyncio.Lock())
    async with lock:
        return await _process(call_id, settings, integrations, bus, clock, manual)


async def _process(
    call_id: str, settings: Settings, integrations: Integrations, bus: EventBus, clock: Clock, manual: bool
) -> dict[str, Any]:
    call = db.get_call(call_id)  # read after taking the lock: an earlier run may have done the work
    lead = db.get_lead(call.lead_id) if call else None
    if call is None or lead is None:
        raise KeyError(call_id)
    delivery: dict[str, Any] = dict(call.delivery or {})
    unanswered = call.outcome in UNANSWERED
    transcript = [] if unanswered else call.transcript  # a voicemail greeting is not a conversation

    def record(name: str, status: str, detail: str = "", **extra: Any) -> None:
        delivery[name] = {"status": status, "detail": detail, "ts": clock().isoformat(), **extra}
        db.update_call(call_id, delivery=dict(delivery))

    now = clock()
    key_expired = call.ended_at is None or now - call.ended_at > IDEMPOTENCY_KEY_LIFE
    for name in (*NOT_REPEATABLE, "email") if key_expired else NOT_REPEATABLE:
        if (delivery.get(name) or {}).get("status") == "running":
            record(name, "failed", "interrupted; delivery unknown", in_doubt=True)
    # An email that failed without a clear refusal can be repeated safely only while its key is alive.
    email, asked_first = delivery.get("email") or {}, False
    if key_expired and email.get("maybe_sent"):
        record("email", "failed", "it may have been delivered; retry once more to send it anyway", in_doubt=True)
        asked_first = True
    db.update_call(call_id, status=CallStatus.PROCESSING)
    await bus.publish(call_id, "postcall_started", {"steps": list(STEPS)})

    lead_d = lead.model_dump(include={"name", "phone", "email", "address", "state"})
    recording = Path(call.recording_path) if call.recording_path else None
    # A repeated email must have the same content while its idempotency key is alive, so the link's
    # expiry counts from the end of the call. After that, a fresh link is more useful.
    link_from = now if key_expired else call.ended_at
    recording_url = signed_recording_url(settings, call_id, now=link_from) if recording else ""
    summary = CallSummary.model_validate(call.summary) if call.summary else None

    async def step(name: str, fn) -> None:
        before = delivery.get(name) or {}
        if before.get("status") in ("ok", "skipped"):
            return
        if before.get("in_doubt") and (not manual or (name == "email" and asked_first)):
            await bus.publish(call_id, "postcall_step", {"step": name, **before})
            return
        if unanswered and name in ("email", "slack"):
            record(name, "skipped", "nobody answered")
        else:
            record(name, "running")
            await bus.publish(call_id, "postcall_step", {"step": name, "status": "running"})
            try:
                record(name, "ok", await fn())
            except Exception as e:
                if isinstance(e, IntegrationError | httpx.HTTPError):  # expected now and then; the trace adds nothing
                    logger.warning(f"[{call_id}] post-call step {name} failed: {type(e).__name__}")
                else:
                    logger.exception(f"[{call_id}] post-call step {name} failed")
                # A refusal now says nothing about an earlier attempt whose reply was lost.
                unclear = {"maybe_sent": True} if name == "email" and (
                    before.get("maybe_sent") or before.get("status") == "running" or not _refused(e)) else {}
                record(name, "failed", f"{type(e).__name__}: {e}"[:300], **unclear)
        await bus.publish(call_id, "postcall_step", {"step": name, **delivery[name]})

    async def do_summary() -> str:
        nonlocal summary
        usage: dict[str, Any] = {}
        summary = await summarize(settings, transcript, lead_d, call.facts, call.disposition, usage)
        costs.add(call_id, usage)
        db.update_call(call_id, summary=summary.model_dump())
        return f"score {summary.score} via {summary.source}"

    def need_summary() -> CallSummary:
        if summary is None:
            raise RuntimeError("summary step has not succeeded")
        return summary

    async def do_crm() -> str:
        s = need_summary()
        note = f"Voice agent call {call_id} ({call.disposition}). Score {s.score}/100.\n{s.summary}\n" \
               f"Next: {s.next_action}\nRecording: {recording_url or 'n/a'}"
        rec = await integrations.crm.sync(lead_d, call.disposition or "no_conversation", note)
        return f"{integrations.crm.mode}: contact {rec.id} -> {rec.status}"

    async def do_email() -> str:
        s = need_summary()
        msg_id = await integrations.email.send(
            to=settings.email_to or "sales@example.com",
            subject=f"[{s.score}/100] {lead.name} - {call.disposition or 'call'} - SunPeak voice agent",
            html=render_email(lead_d, call, s, recording_url),
            attachment=recording,
            idempotency_key=email_key(call_id),
        )
        return f"{integrations.email.mode}: {msg_id}"

    async def do_slack() -> str:
        s = need_summary()
        text, blocks = render_slack(lead_d, call, s, recording_url)
        return f"{integrations.slack.mode}: {await integrations.slack.send(text, blocks)}"

    for name, fn in zip(STEPS, (do_summary, do_crm, do_email, do_slack), strict=True):
        await step(name, fn)

    ok = all((delivery.get(n) or {}).get("status") in ("ok", "skipped") for n in STEPS)
    final = CallStatus.NO_ANSWER if unanswered else CallStatus.COMPLETED
    db.update_call(call_id, status=final if ok else CallStatus.FAILED)
    if cost := db.get_call(call_id).cost:
        await bus.publish(call_id, "cost", costs.event(cost))
    await bus.publish(call_id, "postcall_finished", {"ok": ok})
    return delivery


TRANSFER_TEXT = {
    "connected": "accepted by a person",
    "no_answer": "asked for a person, nobody accepted: call back",
    "failed": "asked for a person, the transfer failed: call back",
    "simulated": "simulated (no phone call)",
}


def _facts_rows(call: db.Call, s: CallSummary) -> list[tuple[str, str]]:
    est = call.facts.get("solar_estimate") or {}
    appt = call.facts.get("appointment") or {}
    transfer = (call.facts.get("transfer") or {}).get("status")
    rows = [
        ("Disposition", call.disposition or "-"),
        ("Qualified", "yes" if s.qualified else "no"),
        ("Homeowner", s.homeowner),
        ("Monthly bill", f"${s.monthly_bill_usd:.0f}" if s.monthly_bill_usd else "-"),
        ("Roof", s.roof),
        ("Timeline", s.timeline),
        ("Est. system / savings", f"{est['system_kw']} kW / ${est['annual_savings_usd']:,}/yr" if est else "-"),
        ("Site survey", appt.get("spoken", "-")),
        ("Next action", s.next_action),
    ]
    if transfer:
        rows.insert(1, ("Transfer", TRANSFER_TEXT.get(transfer, transfer)))
    return rows


def render_email(lead: dict[str, Any], call: db.Call, s: CallSummary, recording_url: str) -> str:
    e = html.escape
    rows = "".join(f"<tr><td style='color:#666;padding:4px 12px 4px 0'>{e(k)}</td><td>{e(v)}</td></tr>"
                   for k, v in _facts_rows(call, s))
    transcript = "".join(
        f"<p style='margin:4px 0'><b>{'Ava' if t['role'] == 'agent' else e(lead['name'])}:</b> {e(t['text'])}</p>"
        for t in call.transcript
    )
    rec = f"<p><a href='{e(recording_url)}'>Listen to the recording</a> (also attached)</p>" if recording_url else \
        "<p>No recording was captured.</p>"
    return f"""<div style="font-family:system-ui,sans-serif;max-width:640px">
<h2 style="margin-bottom:4px">{e(lead['name'])} &middot; score {s.score}/100</h2>
<p style="color:#555;margin-top:0">{e(lead['phone'])} &middot; {e(lead.get('address') or '')}</p>
<p>{e(s.summary)}</p>{rec}<table>{rows}</table>
<h3>Transcript</h3>{transcript or '<p>(empty)</p>'}
<p style="color:#999;font-size:12px">Call {e(call.id)}</p></div>"""


def _slack_text(text: str) -> str:
    """Stops lead-supplied text from becoming a Slack mention or link."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_slack(lead: dict[str, Any], call: db.Call, s: CallSummary, recording_url: str):
    emoji = ":large_green_circle:" if s.qualified else ":white_circle:"
    text = f"{emoji} {_slack_text(lead['name'])} - {call.disposition or 'call'} - score {s.score}/100"
    fields = [{"type": "mrkdwn", "text": f"*{k}*\n{_slack_text(v)}"} for k, v in _facts_rows(call, s)[:8]]
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": text[:150]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": _slack_text(s.summary)}},
        {"type": "section", "fields": fields},
    ]
    if recording_url:
        link = f":studio_microphone: <{recording_url}|Play recording>"
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": link}})
    return text, blocks
