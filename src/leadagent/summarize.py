"""Post-call analysis: summary, structured qualification fields and a lead score."""

from __future__ import annotations

import json
import re
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field

from leadagent.agent.tools import missing_preconditions
from leadagent.config import Settings


class ModelSummary(BaseModel):
    """What the model is asked for. Fields that tools already know are overwritten by apply_facts."""

    summary: str = Field(description="2-3 sentence summary for a sales rep")
    qualified: bool
    score: int = Field(ge=0, le=100, description="Lead quality 0-100")
    homeowner: str = Field(description="yes | no | unknown")
    monthly_bill_usd: float | None = None
    roof: str = Field(default="unknown", description="age / condition / shading as stated")
    timeline: str = Field(default="unknown")
    objections: list[str] = Field(default_factory=list)
    sentiment: str = Field(default="neutral", description="positive | neutral | negative")
    next_action: str = Field(description="Concrete next step for the sales team")


class CallSummary(ModelSummary):
    booking: str = ""  # when the site survey is, from tool facts only
    source: str = "claude"


def _render_transcript(transcript: list[dict[str, Any]]) -> str:
    return "\n".join(f"{'AGENT' if t['role'] == 'agent' else 'LEAD'}: {t['text']}" for t in transcript)


async def summarize(
    settings: Settings,
    transcript: list[dict[str, Any]],
    lead: dict[str, Any],
    facts: dict[str, Any],
    disposition: str,
    usage: dict[str, Any] | None = None,
) -> CallSummary:
    """`usage`, if given, receives the tokens the request used, in the shape costs.add takes."""
    summary = await _summarize(settings, transcript, lead, facts, disposition, {} if usage is None else usage)
    return apply_facts(summary, facts, disposition) if transcript else summary


def apply_facts(summary: CallSummary, facts: dict[str, Any], disposition: str) -> CallSummary:
    """Replace whatever the summary claims with what the tools recorded."""
    appointment = facts.get("appointment") or {}
    booked = bool(appointment)
    qualified = disposition not in ("dnc_request", "not_qualified") and (booked or not missing_preconditions(facts))
    score = 0 if disposition == "dnc_request" else min(summary.score, 100 if booked else 79 if qualified else 49)
    text, next_action = summary.summary, summary.next_action
    if not booked and (summary.booking or re.search(r"\b(re)?(book|schedul)", text, re.IGNORECASE)):
        text += " (Correction: the records show no confirmed site survey booking.)"
    if summary.qualified and not qualified:
        text += " (Correction: the answers recorded on this call do not qualify the lead.)"

    alerts = []
    if doubt := facts.get("booking_in_doubt"):
        alerts.append(f"Check the calendar: the booking for {doubt['spoken']} was not confirmed. Call the lead.")
    if stale := facts.get("stale_booking"):
        alerts.append(f"Cancel the old booking {stale['id']} ({stale['spoken']}) by hand.")
    if appointment.get("confirmation"):
        alerts.append("The lead has no email: confirm the survey by phone.")
    if callback := facts.get("callback"):
        alerts.append(f"Call back at {callback['local']} ({callback['tz']}).")
    if disposition == "dnc_request":
        alerts, next_action = [], "Do not contact."
    return summary.model_copy(update={
        "summary": text,
        "qualified": qualified,
        "score": score,
        "homeowner": (facts.get("answers") or {}).get("homeowner") or summary.homeowner,
        "monthly_bill_usd": facts.get("monthly_bill_usd"),
        "booking": appointment.get("spoken", ""),
        "next_action": " ".join([*alerts, next_action]),
    })


async def _summarize(
    settings: Settings,
    transcript: list[dict[str, Any]],
    lead: dict[str, Any],
    facts: dict[str, Any],
    disposition: str,
    usage: dict[str, Any],
) -> CallSummary:
    if not transcript:
        return CallSummary(
            summary="No conversation took place (no answer, voicemail, or immediate hang-up).",
            qualified=False, score=0, homeowner="unknown",
            next_action="Retry the call later in the lead's calling window.", source="rules",
        )
    if not settings.claude_ready or settings.force_mocks:
        return rule_based_summary(transcript, facts, disposition)

    from leadagent import claude

    client, model = claude.client(settings), claude.model_id(settings, settings.anthropic_summary_model)
    prompt = (
        f"Lead: {lead}\nDisposition chosen by the agent: {disposition}\n"
        f"Facts from tools (address check, solar estimate, booking): {facts}\n\n"
        f"Transcript:\n{_render_transcript(transcript)}\n\n"
        "Score: 80-100 booked and clearly qualified; 50-79 qualified but not booked or minor doubts; "
        "20-49 weak fit; 0-19 not a fit or asked not to be called. Use only what the transcript supports."
    )
    try:
        resp = await client.messages.parse(
            model=model,
            max_tokens=8000,  # includes thinking
            output_config={"effort": "low"},
            output_format=ModelSummary,
            messages=[{"role": "user", "content": prompt}],
        )
        u = resp.usage
        usage["claude"] = {model: {
            "input": u.input_tokens, "output": u.output_tokens,
            "cache_read": u.cache_read_input_tokens or 0, "cache_write": u.cache_creation_input_tokens or 0}}
        if resp.stop_reason != "end_turn" or resp.parsed_output is None:
            raise RuntimeError(f"no usable answer: {resp.stop_reason}")
        text = next(b.text for b in resp.content if b.type == "text")
        return CallSummary.model_validate({**json.loads(text), "source": "claude"})
    except Exception as e:
        logger.warning(f"Claude summary failed, using rules: {e}")
        return rule_based_summary(transcript, facts, disposition)


def rule_based_summary(transcript: list[dict[str, Any]], facts: dict[str, Any], disposition: str) -> CallSummary:
    """Deterministic fallback so delivery never blocks on the LLM."""
    booked = "appointment" in facts
    bill = facts.get("monthly_bill_usd")
    in_area = (facts.get("address") or {}).get("in_service_area")
    score = {"qualified": 70, "transferred": 65, "callback": 40, "not_qualified": 15, "dnc_request": 0}.get(
        disposition, 30
    )
    score += 20 if booked else 0
    score += 10 if bill and bill >= 150 else 0
    score = min(score, 100)
    est = facts.get("solar_estimate") or {}
    parts = [f"Call ended with disposition '{disposition or 'unknown'}' after {len(transcript)} turns."]
    if bill:
        savings = est.get("annual_savings_usd", "?")
        parts.append(f"Lead reported a ~${bill:.0f}/mo bill; estimated savings ${savings}/yr.")
    if booked:
        parts.append(f"Site survey booked for {facts['appointment']['spoken']}.")
    answers = facts.get("answers") or {}
    roof = [f"{answers['roof_age_years']:.0f} years old"] if "roof_age_years" in answers else []
    roof += [f"shade: {answers['roof_shaded']}"] if "roof_shaded" in answers else []
    return CallSummary(
        summary=" ".join(parts),
        qualified=disposition == "qualified" or booked,
        score=score,
        homeowner=answers.get("homeowner", "unknown"),
        roof=", ".join(roof) or "unknown",
        timeline=answers.get("timeline", "unknown"),
        monthly_bill_usd=bill,
        next_action="Confirm the site survey by text the day before." if booked
        else "Do not contact." if disposition == "dnc_request"
        else "Review transcript and follow up." if in_area is not False
        else "Out of service area; no follow-up.",
        source="rules",
    )
