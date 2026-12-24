"""Operator API for campaigns. server.py applies require_operator to every route here."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func
from sqlmodel import col, select

from leadagent import db
from leadagent.campaign import Campaign, CampaignItem, CampaignStatus, funnel
from leadagent.intake import MAX_CSV_BYTES, import_csv

router = APIRouter()

MAX_ITEMS_SHOWN = 500


class NewCampaign(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    mode: Literal["phone", "simulated"] = "phone"
    max_attempts: int = Field(default=4, ge=1, le=10)
    day_offsets: list[int] = [0, 1, 3, 7]
    max_concurrent: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def check_offsets(self) -> NewCampaign:
        if self.day_offsets[:1] != [0] or self.day_offsets != sorted(set(self.day_offsets)):
            raise ValueError("day_offsets must start at 0 and increase")
        if len(self.day_offsets) < self.max_attempts:
            raise ValueError("day_offsets needs one entry per attempt")
        return self


def _view(campaign: Campaign) -> dict[str, Any]:
    with db.session_scope() as s:
        states = s.exec(select(CampaignItem.status, func.count()).where(CampaignItem.campaign_id == campaign.id)
                        .group_by(CampaignItem.status)).all()
    label = "SIMULATED: scripted conversations, no phone calls" if campaign.mode == "simulated" else ""
    return {**campaign.model_dump(mode="json"), "label": label, "items_by_state": dict(states)}


def _get(campaign_id: int) -> Campaign:
    with db.session_scope() as s:
        campaign = s.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(404, "campaign not found")
    return campaign


def _set_status(campaign_id: int, status: CampaignStatus, reason: str = "") -> dict[str, Any]:
    _get(campaign_id)
    with db.write_session() as s:
        campaign = s.get(Campaign, campaign_id)
        campaign.status, campaign.reason, campaign.consecutive_failures = status.value, reason, 0
        s.add(campaign)
    return _view(campaign)


@router.get("/api/campaigns")
async def list_campaigns() -> list[dict[str, Any]]:
    with db.session_scope() as s:
        campaigns = s.exec(select(Campaign).order_by(col(Campaign.id).desc())).all()
    return [_view(c) for c in campaigns]


@router.post("/api/campaigns")
async def create_campaign(body: NewCampaign, request: Request) -> dict[str, Any]:
    with db.write_session() as s:
        campaign = Campaign(**body.model_dump(), created_at=request.app.state.s.clock())
        s.add(campaign)
    return _view(campaign)


@router.get("/api/campaigns/{campaign_id}")
async def get_campaign(campaign_id: int) -> dict[str, Any]:
    campaign = _get(campaign_id)
    with db.session_scope() as s:
        rows = s.exec(select(CampaignItem, db.Lead.name).join(db.Lead, col(db.Lead.id) == col(CampaignItem.lead_id))
                      .where(CampaignItem.campaign_id == campaign_id)
                      .order_by(col(CampaignItem.next_at), col(CampaignItem.id)).limit(MAX_ITEMS_SHOWN)).all()
    return {**_view(campaign), "funnel": funnel(campaign_id),
            "items": [{**item.model_dump(mode="json"), "lead_name": name} for item, name in rows]}


@router.post("/api/campaigns/{campaign_id}/start")
async def start_campaign(campaign_id: int, request: Request) -> dict[str, Any]:
    if _get(campaign_id).mode == "phone" and request.app.state.s.integrations.telephony.mode == "mock":
        return _set_status(campaign_id, CampaignStatus.PAUSED,
                           "Twilio is not configured, so no phone call can be placed. Set the TWILIO_* keys, or use a "
                           "simulated campaign.")
    return _set_status(campaign_id, CampaignStatus.RUNNING)


@router.post("/api/campaigns/{campaign_id}/pause")
async def pause_campaign(campaign_id: int) -> dict[str, Any]:
    """Stops new dials. Calls in progress go on."""
    return _set_status(campaign_id, CampaignStatus.PAUSED, "paused by the operator")


@router.post("/api/campaigns/{campaign_id}/import")
def import_leads(campaign_id: int, file: UploadFile, request: Request) -> dict[str, Any]:
    """Not async, so a large file is imported in a worker thread."""
    _get(campaign_id)
    state = request.app.state.s
    raw = file.file.read(MAX_CSV_BYTES + 1)
    if len(raw) > MAX_CSV_BYTES:
        raise HTTPException(413, "the file is larger than 5 MB")
    try:
        return import_csv(campaign_id, raw, state.settings, state.clock())
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
