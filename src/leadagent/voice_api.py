"""Twilio callbacks for answering-machine detection and warm transfer. Not exercised on a live call.

No operator auth: every route takes `form = Depends(require_twilio)`, which checks Twilio's signature.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from leadagent import db
from leadagent.integrations.telephony import say_and_hangup_twiml, whisper_twiml
from leadagent.security import require_twilio

router = APIRouter()
TwilioForm = Annotated[dict[str, str], Depends(require_twilio)]

SORRY = "I'm sorry, nobody is free to take your call right now. One of our advisors will call you back. Goodbye."


def _xml(body: str) -> Response:
    return Response(body, media_type="application/xml")


def _call(call_id: str) -> db.Call:
    call = db.get_call(call_id)
    if call is None:
        raise HTTPException(404, "call not found")
    return call


def _facts(request: Request, call: db.Call) -> dict[str, Any]:
    """The live session's facts, or the stored ones once the conversation has ended."""
    session = request.app.state.s.calls.sessions.get(call.id)
    return session.facts if session else call.facts


def _transfer_status(request: Request, call_id: str) -> str:
    return (_facts(request, _call(call_id)).get("transfer") or {}).get("status", "")


@router.post("/twilio/amd/{call_id}")
async def machine_detection(call_id: str, request: Request, form: TwilioForm) -> Response:
    """Only a definite machine ends the conversation; 'human' and 'unknown' carry on."""
    _call(call_id)
    state, answered_by = request.app.state.s, form.get("AnsweredBy", "")
    await state.bus.publish(call_id, "answered_by", {"answered_by": answered_by})
    if answered_by.startswith("machine_") or answered_by == "fax":
        await state.calls.mark_voicemail(call_id)
    return Response(status_code=204)


@router.post("/twilio/whisper/{call_id}")
async def whisper(call_id: str, request: Request, form: TwilioForm) -> Response:
    """Tell the closer who is waiting, before the two are connected."""
    call = _call(call_id)
    lead, facts = db.get_lead(call.lead_id), _facts(request, call)
    first_name = (lead.name.split() if lead else [])[:1]
    parts = [f"Solar lead {first_name[0] if first_name else ''} is waiting."]
    if state := (facts.get("address") or {}).get("state") or (lead.state if lead else ""):
        parts.append(f"State: {state}.")
    if bill := facts.get("monthly_bill_usd"):
        parts.append(f"Monthly bill: {bill:.0f} dollars.")
    if reason := (facts.get("transfer") or {}).get("reason"):
        parts.append(f"Reason: {reason}.")
    base_url = request.app.state.s.settings.public_base_url
    return _xml(whisper_twiml(" ".join(parts), f"{base_url}/twilio/whisper-accept/{call_id}"))


@router.post("/twilio/whisper-accept/{call_id}")
async def whisper_accept(call_id: str, request: Request, form: TwilioForm) -> Response:
    _call(call_id)
    if form.get("Digits") != "1":
        return _xml("<Response><Hangup/></Response>")
    await request.app.state.s.calls.transfer_resolved(call_id, "connected")
    if _transfer_status(request, call_id) != "connected":  # too late: the lead was already told nobody is free
        return _xml(say_and_hangup_twiml("Sorry, the caller is no longer waiting."))
    return _xml("<Response><Say>Connecting.</Say></Response>")  # Twilio joins the two when this ends


@router.post("/twilio/transfer/{call_id}")
async def transfer_result(call_id: str, request: Request, form: TwilioForm) -> Response:
    """The closer's leg is over. What Twilio says about it is not proof of acceptance (a voicemail
    also 'completes'), so only the key press counts; transfer_resolved keeps the first result."""
    _call(call_id)
    status = "failed" if form.get("DialCallStatus") == "failed" else "no_answer"
    await request.app.state.s.calls.transfer_resolved(call_id, status)
    if _transfer_status(request, call_id) == "connected":  # they have talked and the closer hung up
        return _xml("<Response><Hangup/></Response>")
    return _xml(say_and_hangup_twiml(SORRY))
