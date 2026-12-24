"""Leads coming in: the signed intake webhook and CSV import.

No operator auth: POST /api/intake/{campaign_id} checks its own HMAC, and must stay the only route here.

The sender puts the Unix time in X-Intake-Timestamp and, in X-Intake-Signature, the hex HMAC-SHA256 with
INTAKE_SECRET over "<timestamp>." followed by the raw request body.
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlmodel import Session, select

from leadagent import campaign, consent, db
from leadagent.campaign import Campaign, CampaignStatus, IntakeEvent
from leadagent.compliance import location_problem, normalize_phone
from leadagent.config import Settings
from leadagent.consent import ConsentInput

router = APIRouter()

MAX_AGE_SECONDS = 300
MAX_INTAKE_BYTES = 64 * 1024
MAX_CSV_BYTES = 5 * 1024 * 1024
MAX_CSV_ROWS = 10_000

CSV_COLUMNS = ("name", "phone", "email", "address", "state", "consent_text", "consent_captured_at",
               "consent_source_url", "ai_voice_disclosed", "not_condition_of_purchase")


class IntakeConsent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    source_url: str
    captured_at: datetime
    ai_voice_disclosed: bool
    not_condition_of_purchase: bool
    ip: str = ""
    user_agent: str = ""


class IntakeLead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    phone: str
    email: str = ""
    address: str = ""
    state: str = ""
    consent: IntakeConsent | None = None


def add_lead(
    s: Session, target: Campaign, details: dict[str, str], given: IntakeConsent | None, settings: Settings, now: datetime,
    *, source: str, consent_error: str = "",
) -> dict[str, Any]:
    """Store a lead with its consent and queue it, in the caller's transaction. The phone must be E.164.

    A number that already has a lead keeps that lead. If a different state is given this time, both count. Without valid consent the lead is stored but not queued.
    """
    phone = details["phone"]
    lead = s.exec(select(db.Lead).where(db.Lead.phone == phone).order_by(db.Lead.id)).first()
    if lead is None:
        lead = db.Lead(**details, consent=False, source=source, created_at=now)
    for key, value in details.items():  # an existing lead only gains what it was missing
        setattr(lead, key, getattr(lead, key) or value)
    if (state := details.get("state", "")) and state not in (lead.state.strip().upper(), *(lead.other_states or [])):
        lead.other_states = [*(lead.other_states or []), state]
    s.add(lead)
    s.flush()

    def outcome(status: str, detail: str = "") -> dict[str, Any]:
        return {"status": status, "lead_id": lead.id, "detail": detail}

    if given is None:
        return outcome("not_queued", consent_error or "no written consent")
    fields = ConsentInput(phone=phone, seller=settings.seller, **given.model_dump())
    if fields.captured_at.tzinfo is None:
        return outcome("not_queued", "the consent capture time needs a UTC offset")
    if problem := consent.problem(fields, phone, settings.seller, now):
        return outcome("not_queued", problem)
    rec = consent.record(lead.id, fields, now=now, session=s)
    if s.get(db.DncEntry, phone) is not None:
        return outcome("not_queued", "number is on do-not-call list")
    if rec.revoked_at is not None:
        return outcome("not_queued", f"the consent was {rec.revoke_reason}")
    if problem := location_problem(lead):
        return outcome("not_queued", problem)
    if campaign.enqueue(s, target, lead, now) is None:
        return outcome("duplicate", "this number is already in the campaign")
    return outcome("queued")


# --------------------------------------------------------------- CSV import
def import_csv(campaign_id: int, raw: bytes, settings: Settings, now: datetime) -> dict[str, Any]:
    """Import a CSV file and report on every row. Raises ValueError if the file as a whole is unusable."""
    if len(raw) > MAX_CSV_BYTES:
        raise ValueError("the file is larger than 5 MB")
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        header = [(h or "").strip().lower() for h in reader.fieldnames or []]
        reader.fieldnames = header
        rows = list(reader)
    except UnicodeDecodeError as e:
        raise ValueError("the file is not UTF-8 text") from e
    except csv.Error as e:
        raise ValueError(f"not a valid CSV file: {e}") from e
    if missing := [c for c in CSV_COLUMNS if c not in header]:
        raise ValueError(f"missing columns: {', '.join(missing)}")
    if len(rows) > MAX_CSV_ROWS:
        raise ValueError(f"the file has more than {MAX_CSV_ROWS} rows")

    report, seen = [], set()
    for number, row in enumerate(rows, 2):  # row 1 is the header
        # One transaction per row: a lead is never stored without its consent, and live calls are not held up.
        result = _import_row(campaign_id, row, seen, settings, now)
        report.append({"row": number, "name": (row.get("name") or "").strip(), **result})
    counts = {status: sum(r["status"] == status for r in report)
              for status in ("queued", "not_queued", "duplicate", "error")}
    return {**counts, "rows": report}


def _import_row(campaign_id: int, row: dict[Any, Any], seen: set[str], settings: Settings, now: datetime) -> dict[str, Any]:
    if None in row or None in row.values():
        return {"status": "error", "lead_id": None, "detail": "wrong number of columns"}
    values = {k: v.strip() for k, v in row.items()}
    phone = normalize_phone(values["phone"])
    if not values["name"] or phone is None:
        detail = f"invalid phone number '{values['phone']}'" if phone is None else "name is missing"
        return {"status": "error", "lead_id": None, "detail": detail}
    if phone in seen:
        return {"status": "duplicate", "lead_id": None, "detail": "this number is already in the file"}
    seen.add(phone)
    details = {"name": values["name"], "phone": phone, "email": values["email"], "address": values["address"],
               "state": values["state"].upper()}
    given, error = None, "no written consent"
    if values["consent_text"]:
        try:
            given = IntakeConsent(text=values["consent_text"], source_url=values["consent_source_url"],
                                  captured_at=values["consent_captured_at"],
                                  ai_voice_disclosed=values["ai_voice_disclosed"] or False,
                                  not_condition_of_purchase=values["not_condition_of_purchase"] or False)
        except ValidationError as e:
            error = "; ".join(f"consent {err['loc'][0]}: {err['msg']}" for err in e.errors())
    with db.write_session() as s:
        return add_lead(s, s.get(Campaign, campaign_id), details, given, settings, now, source="csv import",
                        consent_error=error)


# ------------------------------------------------------------------ webhook
def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


async def _signed_body(request: Request, secret: str, now: datetime) -> bytes:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_INTAKE_BYTES:
            raise HTTPException(413, "body too large")
    timestamp = request.headers.get("x-intake-timestamp", "")
    given = request.headers.get("x-intake-signature", "")
    if not hmac.compare_digest(given.encode(), sign(secret, timestamp, body).encode()):
        raise HTTPException(401, "bad signature")
    if not (timestamp.isascii() and timestamp.isdigit()) or abs(now.timestamp() - int(timestamp)) > MAX_AGE_SECONDS:
        raise HTTPException(401, "timestamp is missing or more than 5 minutes off")
    return body


@router.post("/api/intake/{campaign_id}")
async def intake(campaign_id: int, request: Request) -> dict[str, Any]:
    state = request.app.state.s
    if not state.settings.intake_secret:
        raise HTTPException(503, "intake is disabled: INTAKE_SECRET is not set")
    now = state.clock()
    body = await _signed_body(request, state.settings.intake_secret, now)
    try:
        lead = IntakeLead.model_validate_json(body)
    except ValidationError as e:
        raise HTTPException(422, e.errors(include_url=False, include_context=False, include_input=False)) from e
    phone = normalize_phone(lead.phone)
    if phone is None:
        raise HTTPException(422, "invalid phone number")

    with db.write_session() as s:
        if (earlier := s.get(IntakeEvent, (campaign_id, lead.event_id))) is not None:
            return earlier.result
        target = s.get(Campaign, campaign_id)
        if target is None:
            raise HTTPException(404, "campaign not found")
        details = {"name": lead.name.strip(), "phone": phone, "email": lead.email, "address": lead.address,
                   "state": lead.state.strip().upper()}
        result = add_lead(s, target, details, lead.consent, state.settings, now, source="intake webhook")
        if result["status"] == "queued" and target.status == CampaignStatus.DONE:
            target.status = CampaignStatus.RUNNING.value  # it was only done because its queue ran empty
            s.add(target)
        s.add(IntakeEvent(campaign_id=campaign_id, event_id=lead.event_id, result=result, created_at=now))
    return result
