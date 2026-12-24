"""The campaign runner against the real gate, with a starter that only writes call rows."""

import asyncio
import time
from datetime import UTC, date, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlmodel import select

from leadagent import consent, db, registry, suppression
from leadagent.campaign import Campaign, CampaignItem, CampaignRunner, enqueue, funnel
from leadagent.compliance import evaluate_lead
from leadagent.db import Call, CallStatus

PHOENIX = ZoneInfo("America/Phoenix")
numbers = count(100)


class FakeStarter:
    """Stands in for CallService: the real gate and real call rows, but nobody is dialed."""

    def __init__(self, settings, clock) -> None:
        self.settings, self.clock = settings, clock
        self.dials: list[tuple[int, datetime]] = []  # (lead id, time)
        self.fail_with: SimpleNamespace | None = None
        self.peak = 0

    async def start(self, lead_id: int, mode: str, *, campaign_item_id: int | None = None) -> SimpleNamespace:
        await asyncio.sleep(0)  # let a second runner interleave
        lead, now = db.get_lead(lead_id), self.clock()
        result = evaluate_lead(lead, self.settings, now=now, mode=mode)
        ok = result.allowed and self.fail_with is None
        call = Call(lead_id=lead_id, phone=lead.phone, mode=mode, campaign_item_id=campaign_item_id, created_at=now,
                    compliance=result.as_dicts(), dialed_at=now if result.allowed else None,
                    block_reason=result.reason,
                    status=CallStatus.DIALING if ok else CallStatus.FAILED if result.allowed else CallStatus.BLOCKED)
        with db.write_session() as s:
            s.add(call)
        if not result.allowed:
            return SimpleNamespace(call_id=call.id, status="blocked", reason=result.reason, checks=result.as_dicts(),
                                   code="")
        self.dials.append((lead_id, now))
        if self.fail_with:
            return SimpleNamespace(call_id=call.id, status="failed", checks=[], **vars(self.fail_with))
        with db.session_scope() as s:
            self.peak = max(self.peak, len(s.exec(select(Call).where(Call.status == CallStatus.DIALING)).all()))
        return SimpleNamespace(call_id=call.id, status="dialing", reason="", checks=[], code="")


@pytest.fixture
def world(settings, database, frozen_clock):
    settings.dnc_registry_policy = "optional"
    settings.max_concurrent_calls = 100
    starter = FakeStarter(settings, frozen_clock)
    return SimpleNamespace(settings=settings, clock=frozen_clock, starter=starter,
                           runner=CampaignRunner(starter, frozen_clock, settings))


def add_lead(settings, state: str = "AZ", with_consent: bool = True) -> db.Lead:
    with db.write_session() as s:
        lead = db.Lead(name="Lead", phone=f"+15005550{next(numbers)}", state=state)
        s.add(lead)
    if with_consent:
        consent.record(lead.id, consent.ConsentInput(
            phone=lead.phone, seller=settings.seller, text="I agree", source_url="https://x.example",
            captured_at=datetime(2026, 1, 1, tzinfo=UTC), ai_voice_disclosed=True, not_condition_of_purchase=True))
    return lead


def add_campaign(world, leads, **kw) -> Campaign:
    with db.write_session() as s:
        campaign = Campaign(**{"name": "Test", "status": "running", "max_concurrent": 100, **kw})
        s.add(campaign)
        s.flush()
        for lead in leads:
            assert enqueue(s, campaign, lead, world.clock())
    return campaign


def items(campaign: Campaign) -> list[CampaignItem]:
    with db.session_scope() as s:
        return list(s.exec(select(CampaignItem).where(CampaignItem.campaign_id == campaign.id).order_by(CampaignItem.id)))


def status_of(campaign: Campaign) -> Campaign:
    with db.session_scope() as s:
        return s.get(Campaign, campaign.id)


def end_calls(outcome: str = "no_answer", disposition: str = "no_conversation", **fields) -> None:
    with db.write_session() as s:
        for call in s.exec(select(Call).where(Call.status == CallStatus.DIALING)):
            call.status = CallStatus.NO_ANSWER if outcome == "no_answer" else CallStatus.COMPLETED
            call.outcome, call.disposition = outcome, disposition
            for key, value in fields.items():
                setattr(call, key, value)


async def run_until(world, end: datetime, outcome: str = "no_answer") -> None:
    while world.clock() < end:
        await world.runner.tick()
        end_calls(outcome)
        world.clock.advance(minutes=30)


# ----------------------------------------------------------------- attempts
@pytest.mark.parametrize("outcome", ["no_answer", "busy", "voicemail"])
async def test_attempts_on_days_0_1_3_7_at_different_times(world, outcome):
    campaign = add_campaign(world, [add_lead(world.settings)])  # Monday 10:00 in Phoenix
    start = world.clock()
    await run_until(world, start + timedelta(days=20), outcome)
    local = [at.astimezone(PHOENIX) for _, at in world.starter.dials]
    assert [(t.date() - local[0].date()).days for t in local] == [0, 1, 3, 7]
    assert len({t.hour for t in local}) == 4
    item = items(campaign)[0]
    assert (item.status, item.attempts) == ("exhausted", 4) and "all 4 attempts" in item.reason
    assert status_of(campaign).status == "done"


async def test_a_retry_that_falls_on_a_closed_day_moves_on(world):
    world.clock.set(datetime(2026, 12, 24, 17, 0, tzinfo=UTC))  # Thursday; then Christmas, Saturday, Sunday
    add_campaign(world, [add_lead(world.settings)])
    await run_until(world, world.clock() + timedelta(days=12))
    days = [at.astimezone(PHOENIX).date() for _, at in world.starter.dials]
    assert days == [date(2026, 12, 24), date(2026, 12, 26), date(2026, 12, 28), date(2026, 12, 31)]


async def test_a_conversation_ends_the_item(world):
    campaign = add_campaign(world, [add_lead(world.settings)])
    assert await world.runner.tick() == 1
    end_calls("answered", "qualified")
    await run_until(world, world.clock() + timedelta(days=10))
    assert len(world.starter.dials) == 1
    assert (items(campaign)[0].status, items(campaign)[0].reason) == ("done", "qualified")


async def test_opt_out_between_attempts(world):
    lead = add_lead(world.settings)
    campaign = add_campaign(world, [lead])
    await world.runner.tick()
    end_calls()
    await world.runner.tick()
    suppression.suppress(lead.phone, "asked by email", "dashboard")
    await run_until(world, world.clock() + timedelta(days=10))
    assert len(world.starter.dials) == 1
    assert items(campaign)[0].status == "suppressed" and "opted out" in items(campaign)[0].reason


async def test_opt_out_during_a_call_frees_no_slot_and_is_final(world):
    first, second = add_lead(world.settings), add_lead(world.settings)
    campaign = add_campaign(world, [first, second], max_concurrent=1)
    assert await world.runner.tick() == 1
    suppression.suppress(first.phone, "stop", "transcript")
    assert await world.runner.tick() == 0  # the first call is still live
    end_calls("answered", "dnc_request")
    assert await world.runner.tick() == 1
    assert items(campaign)[0].status == "suppressed"
    assert {f["stage"]: (f["count"], f["of"]) for f in funnel(campaign.id)}["opted_out"] == (1, 2)


@pytest.mark.parametrize("change", ["consent", "stale", "listed"])
async def test_the_gate_runs_again_before_each_attempt(world, change, tmp_path):
    lead = add_lead(world.settings)
    path = tmp_path / "registry.txt"
    path.write_text("5005550999\n")
    registry.load_file(path, ["500"], world.clock().date() - timedelta(days=30), now=world.clock())
    campaign = add_campaign(world, [lead])
    assert await world.runner.tick() == 1
    end_calls()
    if change == "consent":
        with db.write_session() as s:
            s.exec(select(consent.ConsentRecord)).one().revoked_at = world.clock()
    elif change == "listed":
        path.write_text(f"{lead.phone[2:]}\n")
        registry.load_file(path, ["500"], world.clock().date(), now=world.clock())
    await run_until(world, world.clock() + timedelta(days=9))
    assert len(world.starter.dials) == 1
    item = items(campaign)[0]
    if change == "stale":  # an operator can fix this one, so it waits
        assert (item.status, item.attempts) == ("queued", 1) and "31 days" in item.reason
        path.write_text("5005550999\n")
        registry.load_file(path, ["500"], world.clock().date(), now=world.clock())
        await run_until(world, world.clock() + timedelta(days=1))
        assert len(world.starter.dials) == 2
    else:
        assert item.status == "suppressed" and {"consent": "revoked", "listed": "registry"}[change] in item.reason


async def test_item_due_at_night_waits_for_the_morning(world):
    world.clock.set(datetime(2026, 12, 7, 21, 30, tzinfo=PHOENIX).astimezone(UTC))
    campaign = add_campaign(world, [add_lead(world.settings)])
    assert await world.runner.tick() == 0
    item = items(campaign)[0]
    assert item.next_at.astimezone(PHOENIX) == datetime(2026, 12, 8, 9, 0, tzinfo=PHOENIX)
    assert (item.status, item.attempts) == ("queued", 0) and "outside permitted hours" in item.reason
    world.clock.set(item.next_at)
    assert await world.runner.tick() == 1


async def test_number_that_is_already_on_a_call_waits_a_minute(world):
    lead = add_lead(world.settings)
    campaign = add_campaign(world, [lead])
    with db.write_session() as s:
        s.add(Call(id="other", lead_id=lead.id, phone=lead.phone, mode="browser"))
    assert await world.runner.tick() == 0
    assert items(campaign)[0].next_at == world.clock() + timedelta(minutes=1)
    db.update_call("other", status=CallStatus.COMPLETED)
    world.clock.advance(minutes=1)
    assert await world.runner.tick() == 1


# ---------------------------------------------------------------- callbacks
SUNDAY = datetime(2026, 12, 13, 14, 0, tzinfo=ZoneInfo("America/New_York"))
MONDAY = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("America/New_York"))


async def test_callback_on_a_pennsylvania_sunday_moves_to_monday(world):
    campaign = add_campaign(world, [add_lead(world.settings, "PA")], max_attempts=1)
    await world.runner.tick()
    end_calls("answered", "callback", facts={"callback": {"utc": SUNDAY.astimezone(UTC).isoformat()}})
    await world.runner.tick()
    item = items(campaign)[0]
    assert (item.status, item.requested_at, item.next_at) == ("queued", SUNDAY, MONDAY)
    assert "2026-12-13 14:00" in item.reason and "2026-12-14 09:00" in item.reason
    world.clock.set(MONDAY - timedelta(seconds=1))
    assert await world.runner.tick() == 0
    world.clock.set(MONDAY)
    assert await world.runner.tick() == 1


async def test_callback_outside_a_campaign_uses_the_builtin_one(world):
    lead = add_lead(world.settings, "PA")
    facts = {"callback": {"utc": SUNDAY.astimezone(UTC).isoformat()}}
    base = {"lead_id": lead.id, "phone": lead.phone, "status": CallStatus.COMPLETED, "disposition": "callback"}
    with db.write_session() as s:
        s.add(Call(id="real", mode="phone", facts=facts, **base))
        s.add(Call(id="rehearsal", mode="simulated", facts=facts, **base))
        s.add(Call(id="browser", mode="browser", facts=facts, **base))
        s.add(Call(id="no-time", mode="phone", **base))
    for _ in range(3):
        await world.runner.tick()
    with db.session_scope() as s:
        builtin = s.exec(select(Campaign)).one()
        item = s.exec(select(CampaignItem)).one()
    assert (builtin.name, builtin.builtin, builtin.status) == ("Callbacks", True, "running")
    assert (item.source_call_id, item.requested_at, item.next_at) == ("real", SUNDAY, MONDAY)
    world.clock.set(MONDAY)
    assert await world.runner.tick() == 1


# -------------------------------------------------------------- concurrency
async def test_two_runners_start_each_item_once(world):
    leads = [add_lead(world.settings) for _ in range(10)]
    add_campaign(world, leads)
    other = CampaignRunner(world.starter, world.clock, world.settings)
    started = await asyncio.gather(world.runner.tick(), other.tick())
    assert sum(started) == 10 and min(started) > 0
    assert sorted(lead_id for lead_id, _ in world.starter.dials) == [lead.id for lead in leads]


@pytest.mark.parametrize(("per_campaign", "overall"), [(2, 100), (100, 2)])
async def test_concurrency_limits(world, per_campaign, overall):
    world.settings.max_concurrent_calls = overall
    leads = [add_lead(world.settings) for _ in range(10)]
    add_campaign(world, leads[:5], max_concurrent=per_campaign)
    if overall == 2:
        add_campaign(world, leads[5:])
    else:
        with db.write_session() as s:
            for lead in leads[5:]:
                enqueue(s, s.get(Campaign, 1), lead, world.clock())
    for _ in range(5):
        assert await world.runner.tick() == 2
        assert await world.runner.tick() == 0
        end_calls("answered", "qualified")
    assert world.starter.peak == 2 and len(world.starter.dials) == 10


async def test_manual_phone_calls_use_the_global_limit(world):
    world.settings.max_concurrent_calls = 1
    add_campaign(world, [add_lead(world.settings)])
    with db.write_session() as s:
        s.add(Call(id="manual", lead_id=1, phone="+16025550111", mode="phone"))
    assert await world.runner.tick() == 0
    db.update_call("manual", status=CallStatus.COMPLETED)
    assert await world.runner.tick() == 1


# ------------------------------------------------------ restarts and failures
async def test_restart_reconciles_claimed_items(world):
    leads = [add_lead(world.settings) for _ in range(3)]
    campaign = add_campaign(world, leads)
    lost, finished, undialed = items(campaign)
    base = {"mode": "phone", "created_at": world.clock()}
    with db.write_session() as s:  # the process died before start() returned
        for item in s.exec(select(CampaignItem)):
            item.status, item.claimed_at = "claimed", world.clock()
        s.add(Call(id="done", lead_id=leads[1].id, phone=leads[1].phone, campaign_item_id=finished.id, outcome="answered",
                   disposition="qualified", status=CallStatus.COMPLETED, dialed_at=world.clock(), **base))
        s.add(Call(id="cut", lead_id=leads[2].id, phone=leads[2].phone, campaign_item_id=undialed.id,
                   outcome="interrupted", status=CallStatus.NO_ANSWER, **base))
    assert world.runner.reconcile() == 3
    after = items(campaign)
    assert [i.status for i in after] == ["queued", "done", "queued"]
    assert [i.attempts for i in after] == [0, 1, 0]
    await world.runner.tick()
    end_calls("answered", "qualified")
    await run_until(world, world.clock() + timedelta(days=9))
    assert [lead_id for lead_id, _ in world.starter.dials] == [leads[0].id, leads[2].id]


async def test_restart_does_not_apply_an_old_call_twice(world):
    campaign = add_campaign(world, [add_lead(world.settings)])
    for _ in range(2):  # two unanswered attempts
        await world.runner.tick()
        end_calls()
        await world.runner.tick()
        world.clock.set(items(campaign)[0].next_at)
    assert world.runner._claim() is not None  # the third is claimed, then the process dies
    world.runner.reconcile()
    item = items(campaign)[0]
    assert (item.status, item.attempts) == ("queued", 2)
    assert await world.runner.tick() == 1


async def test_five_provider_failures_pause_the_campaign(world):
    campaign = add_campaign(world, [add_lead(world.settings) for _ in range(8)])
    world.starter.fail_with = SimpleNamespace(code="provider_error", reason="twilio: 500")
    await run_until(world, world.clock() + timedelta(days=1))
    assert len(world.starter.dials) == 5
    paused = status_of(campaign)
    assert paused.status == "paused" and "5 provider failures" in paused.reason and "twilio: 500" in paused.reason
    assert {i.status for i in items(campaign)} == {"queued"} and {i.attempts for i in items(campaign)} == {0}


async def test_a_success_resets_the_failure_count(world):
    campaign = add_campaign(world, [add_lead(world.settings) for _ in range(5)], max_concurrent=1)
    real, calls = world.starter.start, count(1)

    async def flaky(*args, **kw):
        if next(calls) % 5:
            raise RuntimeError("connection reset")
        return await real(*args, **kw)

    world.starter.start = flaky
    assert await world.runner.tick() == 1
    assert (status_of(campaign).status, status_of(campaign).consecutive_failures) == ("running", 0)


async def test_unconfigured_phone_pauses_with_the_reason(world):
    campaign = add_campaign(world, [add_lead(world.settings) for _ in range(3)])
    world.starter.fail_with = SimpleNamespace(code="not_configured", reason="set TWILIO_* first")
    await world.runner.tick()
    assert (status_of(campaign).status, status_of(campaign).reason) == ("paused", "set TWILIO_* first")
    assert len(world.starter.dials) == 1


async def test_pausing_stops_new_dials_but_keeps_results(world):
    campaign = add_campaign(world, [add_lead(world.settings) for _ in range(2)], max_concurrent=1)
    await world.runner.tick()
    with db.write_session() as s:
        s.get(Campaign, campaign.id).status = "paused"
    end_calls("answered", "qualified")
    assert await world.runner.tick() == 0
    assert [i.status for i in items(campaign)] == ["done", "queued"]


# ----------------------------------------------------- the app, end to end
def test_simulated_campaign_over_five_leads(auth_client, settings, frozen_clock):
    """Real CallService, tools and post-call pipeline on mocks; the app's own runner does the ticking."""
    settings.dry_run_pace_seconds, settings.campaign_tick_seconds = 0, 0.02
    created = auth_client.post("/api/campaigns", json={"name": "Demo", "mode": "simulated", "max_concurrent": 2}).json()
    url = f"/api/campaigns/{created['id']}"
    header = "name,phone,email,address,state,consent_text,consent_captured_at,consent_source_url," \
             "ai_voice_disclosed,not_condition_of_purchase\n"
    rows = [f'Lead {n},60255501{n:02},l{n}@example.com,"{n} N 7th St, Phoenix, Arizona",AZ,I agree,'
            "2026-11-01T10:00:00-07:00,https://x.example,yes,yes\n" for n in range(5)]
    report = auth_client.post(f"{url}/import", files={"file": ("leads.csv", header + "".join(rows))}).json()
    assert report["queued"] == 5, report
    assert auth_client.post(f"{url}/start").json()["status"] == "running"
    deadline = time.monotonic() + 20
    while (body := auth_client.get(url).json())["status"] != "done" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert body["status"] == "done", body
    assert [i["status"] for i in body["items"]] == ["done"] * 5 and "SIMULATED" in body["label"]
    counts = {f["stage"]: (f["count"], f["of"]) for f in body["funnel"]}
    assert counts["dialed"] == counts["answered"] == (5, 5) and counts["blocked"] == (0, 5)
    with db.session_scope() as s:
        calls = s.exec(select(Call)).all()
    assert len(calls) == 5 and {c.mode for c in calls} == {"simulated"} and {c.dialed_at for c in calls} == {None}


def test_campaign_api_validation_and_phone_mode(auth_client):
    for bad in ({"name": ""}, {"name": "x", "day_offsets": [1, 2]}, {"name": "x", "max_attempts": 5},
                {"name": "x", "mode": "browser"}, {"name": "x", "day_offsets": [0, 3, 1, 7]}):
        assert auth_client.post("/api/campaigns", json=bad).status_code == 422, bad
    created = auth_client.post("/api/campaigns", json={"name": "Phone"}).json()
    assert (created["status"], created["max_attempts"], created["day_offsets"]) == ("draft", 4, [0, 1, 3, 7])
    started = auth_client.post(f"/api/campaigns/{created['id']}/start").json()
    assert started["status"] == "paused" and "Twilio is not configured" in started["reason"]
    assert auth_client.get("/api/campaigns").json()[0]["name"] == "Phone"
    assert auth_client.post("/api/campaigns/99/start").status_code == 404


async def test_shutdown_is_not_a_provider_failure(world):
    """A start refused because the server is closing must not count towards pausing the campaign."""
    campaign = add_campaign(world, [add_lead(world.settings)])

    async def closing(lead_id, mode, *, campaign_item_id=None):
        return SimpleNamespace(call_id="", status="failed", reason="the server is shutting down", checks=[],
                               code="shutting_down")

    world.runner.starter = SimpleNamespace(start=closing)
    assert await world.runner.tick() == 0
    assert status_of(campaign).consecutive_failures == 0 and items(campaign)[0].failures == 0
    world.runner.starter = world.starter  # the server's next start
    assert world.runner.reconcile() == 1
    assert await world.runner.tick() == 1 and len(world.starter.dials) == 1
