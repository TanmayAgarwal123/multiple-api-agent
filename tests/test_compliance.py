from datetime import UTC, datetime

from leadagent.compliance import check_call_allowed
from leadagent.db import Lead


def lead(**kw) -> Lead:
    base = dict(name="Maria", phone="+16025550142", timezone="America/Phoenix", consent=True)
    base.update(kw)
    return Lead(**base)


# Phoenix is UTC-7 year round.
TEN_AM_PHX = datetime(2026, 12, 5, 17, 0, tzinfo=UTC)
TEN_PM_PHX = datetime(2026, 12, 6, 5, 0, tzinfo=UTC)


def failed(result) -> set[str]:
    return {c.name for c in result.checks if not c.passed}


def test_allowed_inside_window():
    r = check_call_allowed(lead(), TEN_AM_PHX, dnc_phones=set())
    assert r.allowed
    assert failed(r) == set()
    assert {c.name for c in r.checks} == {"consent", "dnc", "phone_format", "calling_window"}


def test_blocked_outside_window():
    r = check_call_allowed(lead(), TEN_PM_PHX, dnc_phones=set())
    assert not r.allowed
    assert failed(r) == {"calling_window"}
    assert "22:00" in r.reason


def test_blocked_on_dnc():
    r = check_call_allowed(lead(), TEN_AM_PHX, dnc_phones={"+16025550142"})
    assert not r.allowed and failed(r) == {"dnc"}


def test_blocked_without_consent():
    r = check_call_allowed(lead(consent=False), TEN_AM_PHX, dnc_phones=set())
    assert not r.allowed and failed(r) == {"consent"}


def test_unknown_timezone_blocks_without_crashing():
    r = check_call_allowed(lead(timezone="", state=""), TEN_AM_PHX, dnc_phones=set())
    assert not r.allowed
    assert "unknown timezone" in r.reason


def test_timezone_falls_back_to_state():
    r = check_call_allowed(lead(timezone="", state="AZ"), TEN_AM_PHX, dnc_phones=set())
    assert r.allowed


def test_bad_phone_blocked():
    r = check_call_allowed(lead(phone="555-1234"), TEN_AM_PHX, dnc_phones=set())
    assert failed(r) == {"phone_format"}
