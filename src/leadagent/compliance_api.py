"""Operator API for suppression, consent, registry, audit and evidence.

server.py applies require_operator to every route here.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Form, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import col, select

from leadagent import audit, consent, db, evidence, registry, suppression
from leadagent.audit import AuditEntry, AuditKind
from leadagent.compliance import normalize_phone
from leadagent.consent import ConsentInput, ConsentRecord

router = APIRouter()


class PhoneAndReason(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    phone: str
    reason: str = Field(min_length=1, max_length=500)


def _phone(raw: str) -> str:
    phone = normalize_phone(raw)
    if phone is None:
        raise HTTPException(422, "invalid phone number")
    return phone


# -------------------------------------------------------------- suppression
@router.get("/api/dnc")
async def list_dnc() -> list[dict[str, Any]]:
    with db.session_scope() as s:
        return [e.model_dump(mode="json") for e in s.exec(select(db.DncEntry))]


@router.post("/api/dnc")
async def add_dnc(body: PhoneAndReason, request: Request) -> dict[str, Any]:
    phone, state = _phone(body.phone), request.app.state.s
    added = suppression.suppress(phone, body.reason, "dashboard", now=state.clock())
    await state.calls.stop_ringing(phone)
    return {"phone": phone, "added": added}


@router.post("/api/dnc/remove")
async def remove_dnc(body: PhoneAndReason, request: Request) -> dict[str, Any]:
    phone, state = _phone(body.phone), request.app.state.s
    try:
        suppression.unsuppress(phone, body.reason, state.settings.seller, now=state.clock())
    except KeyError:
        raise HTTPException(404, "number is not on the do-not-call list") from None
    except suppression.UnsuppressRefused as e:
        raise HTTPException(409, str(e)) from e
    return {"phone": phone, "removed": True}


# ------------------------------------------------------------------ consent
def _consent_view(lead: db.Lead, request: Request) -> dict[str, Any]:
    state = request.app.state.s
    seller = state.settings.seller
    with db.session_scope() as s:
        records = s.exec(select(ConsentRecord).where(ConsentRecord.lead_id == lead.id)
                         .order_by(col(ConsentRecord.id).desc())).all()
    problem = consent.problem(consent.latest(lead.phone, seller, lead.id), lead.phone, seller, state.clock())
    return {"lead_id": lead.id, "phone": lead.phone, "seller": seller, "satisfies_gate": problem is None,
            "problem": problem, "records": [r.model_dump(mode="json") for r in records]}


def _lead(lead_id: int) -> db.Lead:
    lead = db.get_lead(lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    return lead


@router.get("/api/leads/{lead_id}/consent")
async def get_consent(lead_id: int, request: Request) -> dict[str, Any]:
    return _consent_view(_lead(lead_id), request)


@router.post("/api/leads/{lead_id}/consent")
async def add_consent(lead_id: int, body: ConsentInput, request: Request) -> dict[str, Any]:
    """Store what was captured. The reply says whether it is enough for the gate."""
    lead = _lead(lead_id)
    fields = body.model_copy(update={"phone": _phone(body.phone)})
    try:
        consent.record(lead_id, fields, now=request.app.state.s.clock())
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return _consent_view(lead, request)


# ----------------------------------------------------------------- registry
@router.get("/api/registry")
async def get_registry(request: Request) -> dict[str, Any]:
    state = request.app.state.s
    version = registry.active_version()
    age = (state.clock().date() - version.downloaded_on).days if version else None
    return {"policy": state.settings.dnc_registry_policy, "max_age_days": registry.MAX_AGE_DAYS, "age_days": age,
            "stale": age is not None and age > registry.MAX_AGE_DAYS,
            "version": version.model_dump(mode="json") if version else None}


@router.post("/api/registry")
def load_registry(
    request: Request, area_codes: Annotated[str, Form()], downloaded_on: Annotated[date, Form()],
    file: UploadFile | None = None,
) -> dict[str, Any]:
    """Load an uploaded registry file, or the one at DNC_REGISTRY_PATH if none is uploaded. Runs in a worker thread."""
    state = request.app.state.s
    codes = area_codes.replace(",", " ").split()
    try:
        if file is not None:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "registry.txt"
                with path.open("wb") as out:
                    shutil.copyfileobj(file.file, out)
                version = registry.load_file(path, codes, downloaded_on, now=state.clock())
        elif (configured := state.settings.dnc_registry_path) is not None:
            version = registry.load_file(configured, codes, downloaded_on, now=state.clock())
        else:
            raise HTTPException(422, "upload a file or set DNC_REGISTRY_PATH")
    except (ValueError, OSError) as e:
        raise HTTPException(422, str(e)) from e
    return version.model_dump(mode="json")


# ------------------------------------------------------- audit and evidence
@router.get("/api/audit/verify")
def verify_audit() -> dict[str, Any]:
    result = audit.verify()
    return {"ok": result.ok, "entries": result.entries, "first_bad_seq": result.first_bad_seq, "head": result.head}


@router.get("/api/decisions")
async def list_decisions() -> list[dict[str, Any]]:
    """The latest gate decisions, newest first."""
    with db.session_scope() as s:
        rows = s.exec(select(AuditEntry, db.Lead.name)
                      .join(db.Call, col(db.Call.id) == col(AuditEntry.call_id), isouter=True)
                      .join(db.Lead, col(db.Lead.id) == col(db.Call.lead_id), isouter=True)
                      .where(AuditEntry.kind == AuditKind.GATE_DECISION.value)
                      .order_by(col(AuditEntry.seq).desc()).limit(50)).all()
    return [{"seq": e.seq, "ts": e.ts, "call_id": e.call_id, "phone": e.phone, "lead_name": name or "?",
             **json.loads(e.data)} for e, name in rows]


@router.get("/api/calls/{call_id}/evidence")
def get_evidence(call_id: str, request: Request, format: Literal["json", "html"] = "json") -> Response:
    try:
        bundle = evidence.build(call_id, now=request.app.state.s.clock())
    except KeyError:
        raise HTTPException(404, "call not found") from None
    name = f"evidence-{bundle['call']['id']}.{format}"
    if format == "html":  # opens in the browser, ready to print; it needs no script or remote content
        headers = {"Content-Disposition": f'inline; filename="{name}"',
                   "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"}
        return Response(evidence.render_html(bundle), media_type="text/html", headers=headers)
    return Response(json.dumps(bundle, indent=2), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})
