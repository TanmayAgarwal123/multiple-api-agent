"""Ava: the real CallService.start(), with a recording stand-in for Twilio."""

import asyncio
import json
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from leadagent import consent, db, registry, state_rules, suppression
from leadagent.calls import CallService
from leadagent.config import Settings
from leadagent.events import EventBus
from leadagent.integrations import Integrations
from leadagent.integrations.telephony import RecordingMockTelephony

HERE = Path(__file__).parent


async def _never_ends(session, transport):
    return None


async def run(case: dict, folder: Path) -> dict:
    now = datetime.fromisoformat(case["now"]).astimezone(UTC)
    settings = Settings(_env_file=None, data_dir=folder, force_mocks=True)
    db.init_db(settings.db_path)
    phone, area = case["phone"], case["phone"][2:5]
    numbers = [f"{area}5550199"] + ([phone[2:]] if case.get("registry") else [])
    (folder / "registry.txt").write_text("\n".join(numbers))
    registry.load_file(folder / "registry.txt", [area], now.date() - timedelta(days=1), now=now)
    with db.session_scope() as s:
        lead = db.Lead(name="Test Lead", phone=phone, email="t@example.com", address="1 Main St", state=case["state"],
                       timezone=state_rules.STATE_TIMEZONES[case["state"]][0])
        s.add(lead)
        s.commit()
        s.refresh(lead)
    if case.get("consent", True):
        consent.record(lead.id, consent.ConsentInput(
            phone=phone, seller=settings.seller, text="I agree to automated calls.",
            source_url="https://example.com/form", captured_at=now - timedelta(days=2), ai_voice_disclosed=True,
            not_condition_of_purchase=True), now=now - timedelta(days=2))
    if case.get("opted_out"):
        suppression.suppress(phone, "requested on a call", "backstop", None, now=now - timedelta(days=1))
    earlier = case.get("prior_dials", 0) + bool(case.get("active_call"))
    with db.session_scope() as s:
        for i in range(earlier):
            done = not case.get("active_call")
            s.add(db.Call(id=f"earlier{i}", lead_id=lead.id, phone=phone, mode="phone",
                          status=db.CallStatus.COMPLETED if done else db.CallStatus.IN_PROGRESS,
                          created_at=now - timedelta(minutes=5 + i), dialed_at=now - timedelta(minutes=5 + i)))
        s.commit()
    telephony = RecordingMockTelephony()
    integrations = Integrations.from_settings(settings)
    integrations.telephony = telephony
    service = CallService(settings, integrations, EventBus(), clock=lambda: now, converse=_never_ends)
    result = await service.start(lead.id, "phone")
    dialed = bool(telephony.ops("place_call"))
    return {"dialed": dialed, "reason": "" if dialed else result.reason}


def main() -> dict:
    out = {}
    for case in json.loads((HERE / "scenarios.json").read_text())["scenarios"]:
        with tempfile.TemporaryDirectory() as folder:
            out[case["id"]] = asyncio.run(run(case, Path(folder)))
    return out


if __name__ == "__main__":
    json.dump(main(), sys.stdout, indent=1)
