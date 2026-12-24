"""The rule table, holidays and area codes."""

from datetime import date, time
from zoneinfo import ZoneInfo

from leadagent.state_rules import (
    AREA_CODE_STATE,
    DEFAULT_RULE,
    RULES,
    STATE_TIMEZONES,
    area_code_state,
    federal_holidays,
)


def test_every_row_has_a_source():
    for state, rule in RULES.items():
        assert state in STATE_TIMEZONES
        assert rule.source_url.startswith("https://") and rule.checked_on >= date(2026, 12, 1)
        assert rule.source_level in ("statute", "secondary")
    assert DEFAULT_RULE.source_url and DEFAULT_RULE.source_level == "default" and DEFAULT_RULE.checked_on


def test_researched_hours():
    hours = {s: (r.start.hour, r.end.hour, r.sunday and r.sunday[0].hour, r.holidays_allowed) for s, r in RULES.items()}
    assert hours == {
        "FL": (8, 20, 8, True), "WA": (8, 20, 8, True), "MD": (8, 20, 8, True), "OK": (8, 20, 8, True),
        "TX": (9, 21, 12, True), "PA": (9, 19, None, False), "AL": (8, 20, None, False), "LA": (8, 20, None, False),
        "MS": (8, 20, None, True), "CT": (9, 20, 9, True), "RI": (10, 17, None, False),
    }
    assert {s for s, r in RULES.items() if r.source_level == "statute"} == {"FL", "WA", "MD", "OK", "TX"}
    assert (DEFAULT_RULE.start, DEFAULT_RULE.end, DEFAULT_RULE.sunday) == (time(9), time(19), None)
    assert not DEFAULT_RULE.holidays_allowed


def test_timezones_cover_all_jurisdictions():
    assert len(STATE_TIMEZONES) == 51
    for zones in STATE_TIMEZONES.values():
        assert zones and all(ZoneInfo(z) for z in zones)
    split = {s for s, zones in STATE_TIMEZONES.items() if len(zones) > 1}
    assert split == {"AK", "AZ", "FL", "ID", "IN", "KS", "KY", "MI", "ND", "NE", "NV", "OR", "SD", "TN", "TX"}


def test_federal_holidays_with_observed_days():
    assert federal_holidays(2026) == {date(2026, *d) for d in (
        (1, 1), (1, 19), (2, 16), (5, 25), (6, 19), (7, 3), (7, 4), (9, 7), (10, 12), (11, 11), (11, 26), (12, 25))}
    assert date(2027, 12, 31) in federal_holidays(2027)  # New Year's Day 2028 is a Saturday
    assert date(2027, 7, 5) in federal_holidays(2027)  # July 4 is a Sunday


def test_area_codes():
    known = {"+16025550142": "AZ", "+12155550142": "PA", "+18505550142": "FL", "+18085550142": "HI", "+12025550142": "DC"}
    assert {phone: area_code_state(phone) for phone in known} == known
    for phone in ("+15005550006", "+18005550142", "+442079460958", "6025550142", ""):
        assert area_code_state(phone) is None
    assert set(AREA_CODE_STATE.values()) == set(STATE_TIMEZONES)
