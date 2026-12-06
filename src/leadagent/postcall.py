"""Post-call pipeline: summarize -> CRM -> email (with recording) -> Slack.

Each step records its own status on the call. Steps already marked `ok` are
skipped, so `process_call` can be re-run safely to retry only what failed.
"""

from __future__ import annotations

import html
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger

from leadagent import db
from leadagent.config import Settings
from leadagent.events import EventBus
from leadagent.integrations import Integrations
from leadagent.summarize import CallSummary, summarize

STEPS = ("summary", "crm", "email", "slack")


async def process_call(call_id: str, settings: Settings, integrations: Integrations, bus: EventBus) -> dict[str, Any]:
    call = db.get_call(call_id)
    lead = db.get_lead(call.lead_id) if call else None
    if call is None or lead is None:
        raise KeyError(call_id)
    delivery: dict[str, Any] = dict(call.delivery or {})
    db.update_call(call_id, status=db.CallStatus.PROCESSING)
    await bus.publish(call_id, "postcall_started", {"steps": list(STEPS)})

    lead_d = lead.model_dump(include={"name", "phone", "email", "address", "state"})
    recording = Path(call.recording_path) if call.recording_path else None
    recording_url = f"{settings.public_base_url}/recordings/{call_id}.wav" if recording else ""
    summary = CallSummary.model_validate(call.summary) if call.summary else None

    async def step(name: str, fn) -> None:
        if (delivery.get(name) or {}).get("status") == "ok":
            return
        await bus.publish(call_id, "postcall_step", {"step": name, "status": "running"})
        try:
            detail = await fn()
            delivery[name] = {"status": "ok", "detail": detail, "ts": datetime.now(UTC).isoformat()}
        except Exception as e:
            logger.exception(f"[{call_id}] post-call step {name} failed")
            delivery[name] = {"status": "failed", "detail": f"{type(e).__name__}: {e}"[:300],
                              "ts": datetime.now(UTC).isoformat()}
        db.update_call(call_id, delivery=dict(delivery))
        await bus.publish(call_id, "postcall_step", {"step": name, **delivery[name]})

    async def do_summary() -> str:
        nonlocal summary
        summary = await summarize(settings, call.transcript, lead_d, call.facts, call.disposition)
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
        )
        return f"{integrations.email.mode}: {msg_id}"

    async def do_slack() -> str:
        s = need_summary()
        text, blocks = render_slack(lead_d, call, s, recording_url)
        return f"{integrations.slack.mode}: {await integrations.slack.send(text, blocks)}"

    for name, fn in zip(STEPS, (do_summary, do_crm, do_email, do_slack), strict=True):
        await step(name, fn)

    ok = all((delivery.get(n) or {}).get("status") == "ok" for n in STEPS)
    db.update_call(call_id, status=db.CallStatus.COMPLETED if ok else db.CallStatus.FAILED)
    await bus.publish(call_id, "postcall_finished", {"ok": ok})
    return delivery


def _facts_rows(call: db.Call, s: CallSummary) -> list[tuple[str, str]]:
    est = call.facts.get("solar_estimate") or {}
    appt = call.facts.get("appointment") or {}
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
<h3>Transcript</h3>{transcript or '<p>(empty)</p>'}</div>"""


def render_slack(lead: dict[str, Any], call: db.Call, s: CallSummary, recording_url: str):
    emoji = ":large_green_circle:" if s.qualified else ":white_circle:"
    text = f"{emoji} {lead['name']} - {call.disposition or 'call'} - score {s.score}/100"
    fields = [{"type": "mrkdwn", "text": f"*{k}*\n{v}"} for k, v in _facts_rows(call, s)[:8]]
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": text[:150]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": s.summary}},
        {"type": "section", "fields": fields},
    ]
    if recording_url:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f":studio_microphone: <{recording_url}|Play recording>"}})
    return text, blocks
