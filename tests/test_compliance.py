"""The gate: every check, the decision and next_allowed_at."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from leadagent import consent, db, registry, state_rules, suppression
from leadagent.compliance import (
    GateContext,
    applicable_rules,
    candidate_zones,
    check_call_allowed,
    evaluate_lead,
    next_allowed_at,
    normalize_phone,
    policy_version,
    window_open,
)
from leadagent.consent import ConsentRecord
from leadagent.db import Lead

NO_AREA = "+15005550100"  # 500 belongs to no state, so only the lead's own state rule applies
CHECKS = ["consent", "dnc", "national_dnc", "phone_format", "location", "calling_window", "frequency_cap", "in_flight",
          "crm_suppression"]


def lead(**kw) -> Lead:
    return Lead(**{"name": "Maria", "phone": NO_AREA, "state": "AZ", **kw})


def consent_for(phone: str, **kw) -> ConsentRecord:
    return ConsentRecord(**{
        "id": 7, "lead_id": 1, "phone": phone, "text": "I agree", "seller": "SunPeak Solar", "source_url": "https://x.example",
        "captured_at": datetime(2025, 1, 1, tzinfo=UTC), "ai_voice_disclosed": True, "not_condition_of_purchase": True, **kw})


def context(who: Lead, now: datetime, **kw) -> GateContext:
    return GateContext(**{"now_utc": now, "mode": "phone", "consent": consent_for(who.phone), "dnc_phones": frozenset(),
                          "registry_status": "clear", "attempts_24h": 0, "in_flight": False, **kw})


def local(zone: str, *when: int) -> datetime:
    return datetime(*when, tzinfo=ZoneInfo(zone)).astimezone(UTC)


TEN_AM = local("America/Phoenix", 2026, 12, 7, 10, 0)  # a Monday


@pytest.fixture
def check(settings):
    def run(who: Lead, now: datetime = TEN_AM, **kw):
        return check_call_allowed(who, context(who, now, **kw), settings)

    return run


def failed(result) -> set[str]:
    return {c.name for c in result.checks if not c.passed}


def by_name(result, name: str):
    return next(c for c in result.checks if c.name == name)


# ------------------------------------------------------------ single checks
def test_all_checks_run_in_order_and_pass(check):
    r = check(lead())
    assert r.allowed and r.reason == ""
    assert [c.name for c in r.checks] == CHECKS
    assert all(c.enforced and c.rule_source and c.detail for c in r.checks)
    assert {"name", "passed", "enforced", "detail", "rule_source"} <= r.as_dicts()[0].keys()


def test_every_check_is_reported_when_all_fail(check):
    r = check(lead(phone="555-1234", state=""), consent=None, dnc_phones=frozenset({"555-1234"}),
              registry_status="listed", attempts_24h=3, in_flight=True, crm_status="UNQUALIFIED")
    assert not r.allowed and failed(r) == set(CHECKS)


@pytest.mark.parametrize(("change", "name", "reason"), [
    ({"dnc_phones": frozenset({NO_AREA})}, "dnc", "do-not-call"),
    ({"in_flight": True}, "in_flight", "already in progress"),
    ({"crm_status": "unqualified"}, "crm_suppression", "CRM status"),
    ({"crm_known": False}, "crm_suppression", "CRM lookup failed"),
    ({"attempts_24h": 3}, "frequency_cap", "3 of 3"),
])
def test_one_failing_check_blocks(check, change, name, reason):
    r = check(lead(), **change)
    assert not r.allowed and failed(r) == {name} and reason in r.reason


def test_legacy_consent_flag_is_ignored(check):
    assert failed(check(lead(consent=True), consent=None)) == {"consent"}
    assert check(lead(consent=False)).allowed


@pytest.mark.parametrize("phone", ["555-1234", "+1602555014", "+11602555014", "+160255501422", "", "+16025550142\n"])
def test_bad_phone_blocked(check, phone):
    assert "phone_format" in failed(check(lead(phone=phone)))


def test_suppression_matches_a_differently_written_number(check):
    assert "dnc" in failed(check(lead(phone="(602) 555-0142"), dnc_phones=frozenset({"+16025550142"})))


def test_normalize_phone():
    for raw in ("602-555-0142", "(602) 555 0142", "16025550142", "+1 602.555.0142"):
        assert normalize_phone(raw) == "+16025550142"
    assert normalize_phone("+44 20 7946 0958") == "+442079460958"
    for raw in ("", "12345", "abc", "602-555-0142 ext 5", "0025550142"):
        assert normalize_phone(raw) is None


@pytest.mark.parametrize(("status", "required", "optional"), [
    ("clear", True, True), ("listed", False, False), ("stale", False, False), ("not_covered", False, False),
    ("not_loaded", False, True),
])
def test_registry_policy(settings, status, required, optional):
    for policy, allowed in (("required", required), ("optional", optional)):
        settings.dnc_registry_policy = policy
        r = check_call_allowed(lead(), context(lead(), TEN_AM, registry_status=status), settings)
        assert r.allowed is allowed, policy
    c = by_name(r, "national_dnc")
    assert c.passed is (status == "clear")
    assert ("NOT CHECKED" in c.detail) is (status == "not_loaded")


# ---------------------------------------------------- location and hours
@pytest.mark.parametrize(("state", "zone", "when", "allowed"), [
    ("FL", "America/New_York", (2026, 12, 7, 19, 59), True),
    ("FL", "America/New_York", (2026, 12, 7, 20, 0), False),
    ("TX", "America/Chicago", (2026, 12, 6, 11, 59), False),  # Sunday
    ("TX", "America/Chicago", (2026, 12, 6, 12, 0), True),
    ("TX", "America/Chicago", (2026, 12, 5, 8, 59), False),  # Saturday
    ("TX", "America/Chicago", (2026, 12, 5, 9, 0), True),
    ("PA", "America/New_York", (2026, 12, 7, 18, 59), True),
    ("PA", "America/New_York", (2026, 12, 7, 19, 0), False),
    ("PA", "America/New_York", (2026, 12, 25, 12, 0), False),  # Christmas, a Friday
    ("PA", "America/New_York", (2026, 12, 6, 12, 0), False),  # Sunday
    ("CO", "America/Denver", (2026, 12, 7, 8, 59), False),  # no row: the strict default
    ("CO", "America/Denver", (2026, 12, 7, 9, 0), True),
    ("CO", "America/Denver", (2026, 12, 7, 18, 59), True),
    ("CO", "America/Denver", (2026, 12, 7, 19, 0), False),
    ("CO", "America/Denver", (2026, 12, 6, 12, 0), False),  # Sunday
    ("CO", "America/Denver", (2026, 11, 26, 12, 0), False),  # Thanksgiving
])
def test_boundaries(check, state, zone, when, allowed):
    r = check(lead(state=state, timezone=zone, timezone_verified=True), local(zone, *when))
    assert r.allowed is allowed, r.reason
    assert failed(r) <= {"calling_window"}


def test_split_state_must_be_open_in_every_timezone(check):
    for who in (lead(state="FL"), lead(state="FL", timezone="America/New_York")):  # unverified changes nothing
        assert failed(check(who, local("America/New_York", 2026, 12, 7, 8, 30))) == {"calling_window"}
        assert check(who, local("America/New_York", 2026, 12, 7, 9, 30)).allowed
    pensacola = lead(state="FL", timezone="America/Chicago", timezone_verified=True)
    assert not check(pensacola, local("America/Chicago", 2026, 12, 7, 7, 59)).allowed
    assert check(pensacola, local("America/Chicago", 2026, 12, 7, 19, 59)).allowed  # 20:59 Eastern


@pytest.mark.parametrize(("kw", "reason"), [
    ({"state": "FL", "timezone": "America/Los_Angeles", "timezone_verified": True}, "not used in FL"),
    ({"state": "FL", "timezone": "Mars/Base"}, "not used in FL"),
    ({"state": ""}, "missing"),
    ({"state": "", "timezone": "America/New_York"}, "missing"),
    ({"state": "ZZ"}, "unknown state"),
])
def test_bad_location_blocks(check, kw, reason):
    r = check(lead(**kw))
    assert failed(r) == {"location", "calling_window"} and reason in by_name(r, "location").detail


def test_area_code_of_another_state_applies_the_stricter_rule(check):
    sunday_noon = local("America/Chicago", 2026, 12, 6, 13, 0)
    assert check(lead(state="TX"), sunday_noon).allowed
    philadelphia = check(lead(state="TX", phone="+12155550142"), sunday_noon)
    assert failed(philadelphia) == {"calling_window"}
    assert check(lead(state="TX", phone="+12155550142"), TEN_AM).allowed  # the mismatch alone does not block


@pytest.mark.parametrize(("phone", "state", "when"), [
    ("+13015550142", "CA", datetime(2026, 3, 3, 2, 59, tzinfo=UTC)),  # 21:59 in Maryland
    ("+14055550142", "CA", datetime(2026, 3, 3, 2, 59, tzinfo=UTC)),  # 20:59 in Oklahoma
    ("+12125550142", "HI", datetime(2026, 3, 3, 4, 0, tzinfo=UTC)),  # 23:00 in New York
])
def test_area_code_state_is_checked_on_its_own_clock(check, phone, state, when):
    assert failed(check(lead(state=state, phone=phone), when)) == {"calling_window"}
    assert check(lead(state=state, phone=phone), datetime(2026, 3, 2, 20, 0, tzinfo=UTC)).allowed


def test_verified_timezone_does_not_hide_the_area_code_state(check):
    who = lead(state="AZ", phone="+13015550142", timezone="America/Phoenix", timezone_verified=True)
    assert failed(check(who, local("America/New_York", 2026, 12, 7, 20, 30))) == {"calling_window"}


def test_settings_narrow_but_never_widen(settings):
    who, late = lead(), local("America/Phoenix", 2026, 12, 7, 22, 0)
    settings.calling_window_start, settings.calling_window_end = 0, 24
    assert not check_call_allowed(who, context(who, late), settings).allowed
    assert check_call_allowed(who, context(who, TEN_AM), settings).allowed
    settings.calling_window_start = 11
    assert failed(check_call_allowed(who, context(who, TEN_AM), settings)) == {"calling_window"}


def test_no_allowed_call_outside_federal_hours_in_a_whole_year(settings):
    """All 51 jurisdictions, every 15 minutes from 2026-07 to 2027-07, which includes both clock changes."""
    settings.calling_window_start, settings.calling_window_end = 0, 24  # rely on the rules alone
    start = datetime(2026, 7, 1, tzinfo=UTC)
    times = [start + timedelta(minutes=15 * n) for n in range(365 * 96)]
    names = {z for zones in state_rules.STATE_TIMEZONES.values() for z in zones}
    # Worked out here, without the code under test: is it 08:00-21:00 in this zone?
    legal = {name: [8 <= t.astimezone(ZoneInfo(name)).hour < 21 for t in times] for name in names}
    assert len(state_rules.STATE_TIMEZONES) == 51

    cases = [(lead(state=state), zones) for state, zones in state_rules.STATE_TIMEZONES.items()]
    cases += [(lead(state=who.state, timezone=z, timezone_verified=True), (z,))
              for who, zones in cases if len(zones) > 1 for z in zones]
    windows: dict[tuple, list[bool]] = {}
    for who, zones in cases:
        state = who.state
        assert {z.key for z in candidate_zones(who)} == set(zones)
        rules, candidates = applicable_rules(who), candidate_zones(who)
        key = (candidates, tuple(rules.values()))  # many states share both; the gate below still runs for each one
        if key not in windows:
            windows[key] = [window_open(candidates, rules, t, settings) for t in times]
        opened = windows[key]
        for i, is_open in enumerate(opened):
            if is_open and not all(legal[z][i] for z in zones):
                pytest.fail(f"{state} is callable at {times[i]}")
        # The full gate agrees with window_open on both sides of every change.
        changes = [i for i in range(1, len(times)) if opened[i] != opened[i - 1]]
        assert len(changes) > 500, state
        for i in changes:
            for j in (i - 1, i):
                assert check_call_allowed(who, context(who, times[j]), settings).allowed is opened[j]


# ------------------------------------------------------------------- modes
def test_simulated_call_at_night_shows_advisory_checks(check):
    night = local("America/Phoenix", 2026, 12, 7, 23, 0)
    for mode in ("simulated", "browser"):
        r = check(lead(), night, mode=mode, attempts_24h=9, registry_status="not_loaded", crm_known=False)
        assert r.allowed
        for name in ("calling_window", "frequency_cap", "national_dnc"):
            c = by_name(r, name)
            assert (c.passed, c.enforced) == (False, False) and "advisory: no phone call is placed" in c.detail
        for blocked in ({"consent": None}, {"dnc_phones": frozenset({NO_AREA})}, {"in_flight": True}):
            assert not check(lead(), night, mode=mode, **blocked).allowed
    assert not check(lead(), night).allowed


def test_james_is_blocked_in_every_mode(auth_client, settings, frozen_clock):
    with db.session_scope() as s:
        james = s.get(Lead, 3)
    assert james.name == "James Carter"
    for mode in ("phone", "browser", "simulated"):
        r = evaluate_lead(james, settings, now=frozen_clock(), mode=mode)
        assert not r.allowed and "do-not-call" in r.reason


def test_policy_version_follows_the_rules_and_settings(settings, check, monkeypatch):
    before = policy_version(settings)
    assert check(lead()).policy_version == before == policy_version(settings)
    settings.max_attempts_24h = 2
    assert policy_version(settings) != before


# ----------------------------------------------------------- database side
@pytest.fixture
def stored(settings, database) -> Lead:
    """A callable lead in Phoenix, with consent and a registry policy that does not need a file."""
    settings.dnc_registry_policy = "optional"
    with db.write_session() as s:
        who = lead(phone="+16025550142", timezone="America/Phoenix")
        s.add(who)
    consent.record(who.id, consent.ConsentInput(
        phone=who.phone, seller=settings.seller, text="I agree", source_url="https://x.example",
        captured_at=datetime(2026, 1, 1, tzinfo=UTC), ai_voice_disclosed=True, not_condition_of_purchase=True))
    return who


def test_every_state_on_record_for_a_number_counts(settings, stored):
    early = local("America/New_York", 2026, 12, 7, 11, 30)  # 09:30 in Phoenix, 08:30 in Los Angeles
    assert evaluate_lead(stored, settings, now=early, mode="phone").allowed
    with db.write_session() as s:  # another lead with the same number says California
        s.add(lead(phone=stored.phone, state="CA"))
    r = evaluate_lead(stored, settings, now=early, mode="phone")
    assert failed(r) - {"national_dnc"} == {"calling_window"} and "CA" in by_name(r, "location").detail
    at = next_allowed_at(stored, settings, now=early)
    assert at == local("America/Los_Angeles", 2026, 12, 7, 9, 0)
    assert evaluate_lead(stored, settings, now=at, mode="phone").allowed


def add_dials(*times: datetime, lead_id: int = 1, phone: str = "+16025550142") -> None:
    with db.write_session() as s:
        for t in times:
            s.add(db.Call(lead_id=lead_id, phone=phone, status=db.CallStatus.COMPLETED, dialed_at=t))


def test_cap_counts_all_leads_with_the_number_over_24_hours(settings, stored):
    dial = TEN_AM - timedelta(hours=23, minutes=59)
    add_dials(dial, dial)
    assert evaluate_lead(stored, settings, now=TEN_AM, mode="phone").allowed
    add_dials(dial, lead_id=99)
    r = evaluate_lead(stored, settings, now=TEN_AM, mode="phone")
    assert failed(r) - {"national_dnc"} == {"frequency_cap"}
    assert evaluate_lead(stored, settings, now=TEN_AM + timedelta(minutes=1), mode="phone").allowed


def test_settings_cannot_raise_the_cap(settings, stored):
    add_dials(*[TEN_AM - timedelta(hours=1)] * 2)
    settings.max_attempts_24h = 2
    assert not evaluate_lead(stored, settings, now=TEN_AM, mode="phone").allowed
    settings.max_attempts_24h = 99
    assert evaluate_lead(stored, settings, now=TEN_AM, mode="phone").allowed
    add_dials(TEN_AM - timedelta(hours=1))
    assert not evaluate_lead(stored, settings, now=TEN_AM, mode="phone").allowed


def test_next_allowed_at_for_time_based_blocks(settings, stored):
    assert next_allowed_at(stored, settings, now=TEN_AM) == TEN_AM
    saturday_night = local("America/Phoenix", 2026, 12, 5, 21, 30)
    at = next_allowed_at(stored, settings, now=saturday_night)
    assert at == local("America/Phoenix", 2026, 12, 7, 9, 0)  # Sunday is closed
    assert evaluate_lead(stored, settings, now=at, mode="phone").allowed
    assert not evaluate_lead(stored, settings, now=at - timedelta(minutes=1), mode="phone").allowed

    add_dials(*(TEN_AM - timedelta(hours=h) for h in (1, 2, 3)))
    at = next_allowed_at(stored, settings, now=TEN_AM)
    assert at == local("America/Phoenix", 2026, 12, 8, 9, 0)  # 07:00 when the oldest expires, then the window
    assert evaluate_lead(stored, settings, now=at, mode="phone").allowed


def test_next_allowed_at_passes_the_window_in_every_state(settings, stored):
    now = datetime(2026, 12, 24, 6, 0, tzinfo=UTC)  # just before Christmas, with a Sunday close behind
    for state in state_rules.STATE_TIMEZONES:
        who = stored.model_copy(update={"state": state, "timezone": ""})
        at = next_allowed_at(who, settings, now=now)
        assert now <= at <= now + timedelta(days=14)
        assert by_name(evaluate_lead(who, settings, now=at, mode="phone"), "calling_window").passed, state


def test_next_allowed_at_is_none_for_permanent_blocks(settings, stored, tmp_path):
    assert next_allowed_at(stored.model_copy(update={"state": "FL"}), settings, now=TEN_AM) is None  # Phoenix in FL
    settings.max_attempts_24h = 0
    assert next_allowed_at(stored, settings, now=TEN_AM) is None
    settings.max_attempts_24h = 3
    settings.calling_window_start = 24
    assert next_allowed_at(stored, settings, now=TEN_AM) is None  # never open
    settings.calling_window_start = 8
    (tmp_path / "dnc.txt").write_text("6025550142\n")
    registry.load_file(tmp_path / "dnc.txt", ["602"], date(2026, 12, 1), now=TEN_AM)
    assert next_allowed_at(stored, settings, now=TEN_AM) is None
    suppression.suppress(stored.phone, "asked", "test")
    assert next_allowed_at(stored, settings, now=TEN_AM) is None
