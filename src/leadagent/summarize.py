"""Post-call analysis: summary, structured qualification fields and a lead score."""

from __future__ import annotations

from typing import Any

from loguru import logger
from pydantic import BaseModel, Field

from leadagent.config import Settings


class CallSummary(BaseModel):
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
    source: str = "claude"


SUMMARY_TOOL = {
    "name": "record_call_summary",
    "description": "Record the structured outcome of the qualification call.",
    "input_schema": CallSummary.model_json_schema(),
}


def _render_transcript(transcript: list[dict[str, Any]]) -> str:
    return "\n".join(f"{'AGENT' if t['role'] == 'agent' else 'LEAD'}: {t['text']}" for t in transcript)


async def summarize(
    settings: Settings,
    transcript: list[dict[str, Any]],
    lead: dict[str, Any],
    facts: dict[str, Any],
    disposition: str,
) -> CallSummary:
    if not transcript:
        return CallSummary(
            summary="No conversation took place (no answer, voicemail, or immediate hang-up).",
            qualified=False, score=0, homeowner="unknown",
            next_action="Retry the call later in the lead's calling window.", source="rules",
        )
    if not settings.anthropic_api_key or settings.force_mocks:
        return rule_based_summary(transcript, facts, disposition)

    from anthropic import AsyncAnthropic

    client = AsyncAnthropic(api_key=settings.anthropic_api_key)
    prompt = (
        f"Lead: {lead}\nDisposition chosen by the agent: {disposition}\n"
        f"Facts from tools (address check, solar estimate, booking): {facts}\n\n"
        f"Transcript:\n{_render_transcript(transcript)}\n\n"
        "Score: 80-100 booked and clearly qualified; 50-79 qualified but not booked or minor doubts; "
        "20-49 weak fit; 0-19 not a fit or asked not to be called. Use only what the transcript supports."
    )
    try:
        resp = await client.messages.create(
            model=settings.anthropic_summary_model,
            max_tokens=1024,
            tools=[SUMMARY_TOOL],
            tool_choice={"type": "tool", "name": "record_call_summary"},
            messages=[{"role": "user", "content": prompt}],
        )
        block = next(b for b in resp.content if b.type == "tool_use")
        return CallSummary.model_validate(block.input)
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
        parts.append(f"Lead reported a ~${bill:.0f}/mo bill; estimated savings ${est.get('annual_savings_usd', '?')}/yr.")
    if booked:
        parts.append(f"Site survey booked for {facts['appointment']['spoken']}.")
    return CallSummary(
        summary=" ".join(parts),
        qualified=disposition == "qualified" or booked,
        score=score,
        homeowner="unknown",
        monthly_bill_usd=bill,
        next_action="Confirm the site survey by text the day before." if booked
        else "Do not contact." if disposition == "dnc_request"
        else "Review transcript and follow up." if in_area is not False
        else "Out of service area; no follow-up.",
        source="rules",
    )
