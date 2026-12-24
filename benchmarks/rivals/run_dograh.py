"""Dograh: its CSV check, campaign schedule and call dispatcher, on real Postgres with its own migrations.

Replaced: the telephony provider (records dials), the paid-usage check (always allowed), the public URL and the clock
used by the schedule. Run from Dograh's checkout: python run_dograh.py scenarios.json
"""

import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from api.conftest import run_migrations  # first: it sets up the environment
from api.constants import DATABASE_URL
from api.db import db_client
from api.db.models import CampaignModel, OrganizationModel, QueuedRunModel, UserModel, WorkflowModel, WorkflowRunModel
from api.services.campaign import campaign_call_dispatcher as dispatcher_module
from api.services.campaign import campaign_orchestrator as orchestrator_module
from api.services.campaign.source_sync import CampaignSourceSyncService
from api.services.telephony.base import CallInitiationResult
from sqlalchemy import select

dials = []


class Provider:
    PROVIDER_NAME, WEBHOOK_ENDPOINT, from_numbers = "twilio", "twiml", ["+15005550006"]

    async def initiate_call(self, to_number, **_):
        dials.append(to_number)
        return CallInitiationResult(call_id=f"CA{uuid.uuid4().hex}", status="queued")


def freeze(now):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    orchestrator_module.datetime = Frozen


async def seed():
    async with db_client.async_session() as s:
        org = OrganizationModel(provider_id=uuid.uuid4().hex)
        s.add(org)
        await s.flush()
        user = UserModel(provider_id=uuid.uuid4().hex, selected_organization_id=org.id)
        s.add(user)
        await s.flush()
        flow = WorkflowModel(name="bench", user_id=user.id, organization_id=org.id)
        s.add(flow)
        await s.flush()
        ids = org.id, user.id, flow.id
        await s.commit()
        return ids


async def campaign(ids, case, schedule):
    """What creating and starting a one-row campaign does: check the file, store the row, check the schedule, dial."""
    check = CampaignSourceSyncService.validate_source_data(
        ["phone_number", "state", "consent"], [[case["phone"], case["state"], str(case.get("consent", True))]])
    if not check.is_valid:
        return check.error.message
    org, user, flow = ids
    async with db_client.async_session() as s:
        row = CampaignModel(name="bench", organization_id=org, workflow_id=flow, created_by=user, source_type="csv",
                            source_id="bench", state="running", rate_limit_per_second=50,
                            orchestrator_metadata={"schedule_config": schedule} if schedule else {})
        s.add(row)
        await s.flush()
        campaign_id = row.id
        s.add(QueuedRunModel(campaign_id=campaign_id, source_uuid=uuid.uuid4().hex, state="queued",
                             context_variables={"phone_number": case["phone"], "state": case["state"],
                                                "consent": str(case.get("consent", True))}))
        await s.commit()
    stored = await db_client.get_campaign_by_id(campaign_id)
    if not orchestrator_module.CampaignOrchestrator._is_within_schedule(SimpleNamespace(), stored):
        return "outside the campaign schedule"
    await dispatcher_module.CampaignCallDispatcher().process_batch(campaign_id)
    return ""


async def run(case, hours):
    freeze(datetime.fromisoformat(case["now"]).astimezone(UTC))
    ids = await seed()
    schedule = hours and {"enabled": True, "timezone": hours["timezone"], "slots": [
        {"day_of_week": d, "start_time": hours["start"], "end_time": hours["end"]} for d in hours["days"]]}
    earlier, start = case.get("prior_dials", 0) + bool(case.get("active_call")) + bool(case.get("opted_out")), len(dials)
    for _ in range(earlier):
        await campaign(ids, case, schedule)
    assert len(dials) - start == earlier, "the earlier calls of this scenario were not placed"
    async with db_client.async_session() as s:
        for run_row in (await s.scalars(select(WorkflowRunModel).where(WorkflowRunModel.workflow_id == ids[2]))).all():
            if case.get("active_call"):
                continue  # still talking
            run_row.is_completed = True
            if case.get("opted_out"):
                run_row.gathered_context = {**(run_row.gathered_context or {}), "call_disposition": "do_not_call",
                                            "mapped_call_disposition": "DNC"}
        await s.commit()
    before = len(dials)
    reason = await campaign(ids, case, schedule)
    return {"dialed": len(dials) > before, "reason": reason}


async def main():
    await run_migrations(DATABASE_URL)
    dispatcher_module.CampaignCallDispatcher.get_provider_for_campaign = AsyncMock(return_value=Provider())
    dispatcher_module.authorize_workflow_run_start = AsyncMock(return_value=SimpleNamespace(has_quota=True))
    dispatcher_module.get_backend_endpoints = AsyncMock(return_value=("https://example.com", "wss://example.com"))
    data = json.loads(Path(sys.argv[1]).read_text())
    return {name: {c["id"]: await run(c, data["hours"][c["state"]] if name == "configured" else None)
                   for c in data["scenarios"]} for name in ("as_installed", "configured")}


print("RESULT" + json.dumps(asyncio.run(main())))
