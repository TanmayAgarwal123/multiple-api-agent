"""Pre-dial compliance gate (TCPA-style). It fails closed: missing data never passes a check.

Every check is always evaluated (not short-circuited) so the dashboard can show the full checklist for each
attempt. A call is allowed only if every enforced check passed. The rules are described in docs/COMPLIANCE.md.

session.py imports this module, so it must not import agent modules.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlmodel import col, select

from leadagent import consent, db, registry, state_rules
from leadagent.config import Settings
from leadagent.consent import ConsentRecord
from leadagent.db import Lead
from leadagent.registry import RegistryStatus
from leadagent.state_rules import StateRule

E164 = re.compile(r"\+(1[2-9]\d{2}[2-9]\d{6}|[2-9]\d{7,14})", re.ASCII)

FEDERAL_START, FEDERAL_END = time(8), time(21)
MAX_ATTEMPTS_24H = 3
SEARCH_DAYS = 14  # how far next_allowed_at looks ahead

TCPA = "47 CFR 64.1200"
TIME_CHECKS = {"calling_window", "frequency_cap", "in_flight"}  # waiting can fix these
PHONE_ONLY = {"national_dnc", "calling_window", "frequency_cap"}  # advisory when no telephone call is placed


@dataclass
class Check:
    name: str
    passed: bool
    detail: str
    enforced: bool = True  # False: shown as advisory, does not block
    rule_source: str = ""
    permanent: bool = False  # a failure that neither waiting nor a fresh registry file or CRM lookup can fix
    ref: str = ""  # the record relied on, e.g. "consent:12"


@dataclass(frozen=True)
class GateContext:
    """Everything the gate needs besides the lead and settings, loaded by evaluate_lead."""

    now_utc: datetime
    mode: str  # phone | browser | simulated
    consent: ConsentRecord | None  # the newest record, valid or not: the gate validates it itself
    dnc_phones: frozenset[str]
    registry_status: RegistryStatus
    attempts_24h: int
    in_flight: bool
    crm_status: str | None = None
    crm_known: bool = True  # False: a live CRM lookup failed


@dataclass
class ComplianceResult:
    allowed: bool
    checks: list[Check] = field(default_factory=list)
    policy_version: str = ""

    @property
    def reason(self) -> str:
        return "; ".join(c.detail for c in self.checks if c.enforced and not c.passed)

    def as_dicts(self) -> list[dict]:
        return [asdict(c) for c in self.checks]


def normalize_phone(raw: str) -> str | None:
    """E.164, or None if this cannot be a phone number. A number without a country code is read as US."""
    digits = re.sub(r"[\s().\-]", "", raw or "")
    if re.fullmatch(r"1?\d{10}", digits):
        digits = f"+1{digits[-10:]}"
    return digits if E164.fullmatch(digits) else None


# ---------------------------------------------------------------- location
def _state(lead: Lead) -> str:
    return (lead.state or "").strip().upper()


def resolve_timezone(lead: Lead) -> ZoneInfo | None:
    """The zone used to show and speak times to the lead. The gate itself uses candidate_zones."""
    name = lead.timezone or next(iter(state_rules.STATE_TIMEZONES.get(_state(lead), ())), "")
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def location_problem(lead: Lead) -> str | None:
    state = _state(lead)
    zones = state_rules.STATE_TIMEZONES.get(state)
    if not state:
        return "the lead's state is missing"
    if zones is None:
        return f"unknown state '{state}'"
    if lead.timezone and lead.timezone not in zones:
        return f"timezone {lead.timezone} is not used in {state} (expected {' or '.join(zones)})"
    if unknown := [s for s in _states(lead) if s not in state_rules.STATE_TIMEZONES]:
        return f"unknown state '{unknown[0]}' was also given for this number"
    return None


def _states(lead: Lead) -> tuple[str, ...]:
    """The lead's state, then any other state on record for the number."""
    others = (s.strip().upper() for s in lead.other_states or [])
    return tuple(dict.fromkeys(s for s in (_state(lead), *others) if s))


def with_known_states(lead: Lead) -> Lead:
    """A copy whose other_states also has the states of every other lead with this number. Nobody can tell which
    one is right, so the rules and hours of all of them apply."""
    with db.session_scope() as s:
        rows = s.exec(select(Lead).where(Lead.phone == lead.phone, Lead.id != lead.id).order_by(col(Lead.id))).all()
    others = dict.fromkeys(state for row in (lead, *rows) for state in _states(row))
    others.pop(_state(lead), None)
    return Lead(**lead.model_dump(exclude={"other_states"}), other_states=list(others))


def candidate_zones(lead: Lead) -> tuple[ZoneInfo, ...]:
    """Every timezone the lead may be in, () if unknown: those of the states on record and of the area code's state.

    A verified timezone narrows only the lead's own state.
    """
    if location_problem(lead) is not None:
        return ()
    own, *others = _states(lead)
    verified = bool(lead.timezone and lead.timezone_verified)
    names = [lead.timezone] if verified else list(state_rules.STATE_TIMEZONES[own])
    for state in (*others, state_rules.area_code_state(lead.phone or "")):
        if state and state != own:
            names += state_rules.STATE_TIMEZONES.get(state, ())
    return tuple(ZoneInfo(name) for name in dict.fromkeys(names))


# ---------------------------------------------------------- calling window
def applicable_rules(lead: Lead) -> dict[str, StateRule]:
    """The rules of every state on record, and of the phone's area-code state. All of them apply."""
    states = dict.fromkeys(s for s in (*_states(lead), state_rules.area_code_state(lead.phone or "")) if s)
    return {s: state_rules.RULES.get(s, state_rules.DEFAULT_RULE) for s in states}


def _hour(hour: int) -> time:
    return time(max(hour, 0)) if hour < 24 else time.max


def permitted_hours(rule: StateRule, day: date, settings: Settings) -> tuple[time, time] | None:
    """[start, end) on a local date: the state's hours inside the federal ones, narrowed by settings."""
    hours = rule.sunday if day.weekday() == 6 else (rule.start, rule.end)
    if hours is None or (not rule.holidays_allowed and state_rules.is_federal_holiday(day)):
        return None
    start = max(hours[0], FEDERAL_START, _hour(settings.calling_window_start))
    end = min(hours[1], FEDERAL_END, _hour(settings.calling_window_end))
    return (start, end) if start < end else None


def window_open(zones: tuple[ZoneInfo, ...], rules: dict[str, StateRule], now: datetime, settings: Settings) -> bool:
    """True if every rule permits a call in every timezone the lead may be in."""
    for zone in zones:
        local = now.astimezone(zone)
        for rule in rules.values():
            hours = permitted_hours(rule, local.date(), settings)
            if hours is None or not hours[0] <= local.time() < hours[1]:
                return False
    return bool(zones and rules)


def next_window(lead: Lead, settings: Settings, after: datetime) -> datetime | None:
    """The first time at or after `after` when the calling window is open, None if not within 14 days."""
    zones, rules = candidate_zones(lead), applicable_rules(lead)
    if window_open(zones, rules, after, settings):
        return after
    # The window can only open at the start of some rule's hours in some zone.
    openings = set()
    for zone in zones:
        first = after.astimezone(zone).date()
        for day in (first + timedelta(days=n) for n in range(SEARCH_DAYS + 1)):
            for rule in rules.values():
                if hours := permitted_hours(rule, day, settings):
                    openings.add(datetime.combine(day, hours[0], zone).astimezone(UTC))
    limit = after + timedelta(days=SEARCH_DAYS)
    return next((t for t in sorted(openings) if after < t <= limit and window_open(zones, rules, t, settings)), None)


def _window_check(lead: Lead, now: datetime, settings: Settings) -> Check:
    zones, rules = candidate_zones(lead), applicable_rules(lead)
    if not zones:
        return Check("calling_window", False, "unknown location; cannot verify calling hours", rule_source=TCPA)
    is_open = window_open(zones, rules, now, settings)
    times = ", ".join(f"{now.astimezone(z):%a %H:%M} ({z.key})" for z in zones)
    limits = []
    for state, rule in rules.items():
        hours = [permitted_hours(rule, now.astimezone(z).date(), settings) for z in zones]
        shown = dict.fromkeys(f"{h[0]:%H:%M}-{h[1]:%H:%M}" if h else "no calls on this day" for h in hours)
        limits.append(f"{state} {' / '.join(shown)}")
    detail = f"lead local time {times} is {'within' if is_open else 'outside'} permitted hours: {'; '.join(limits)}"
    sources = dict.fromkeys(f"{r.source_url} ({r.source_level}, checked {r.checked_on})" for r in rules.values())
    return Check("calling_window", is_open, detail, rule_source="; ".join([f"{TCPA}(c)(1)", *sources]))


# -------------------------------------------------------------------- gate
def attempt_cap(settings: Settings) -> int:
    return max(0, min(MAX_ATTEMPTS_24H, settings.max_attempts_24h))


@lru_cache
def _policy_hash(values: tuple) -> str:
    tables = (state_rules.RULES, state_rules.DEFAULT_RULE, state_rules.STATE_TIMEZONES, state_rules.AREA_CODE_STATE)
    text = repr((tables, FEDERAL_START, FEDERAL_END, registry.MAX_AGE_DAYS, values))
    return hashlib.sha256(text.encode()).hexdigest()


def policy_version(settings: Settings) -> str:
    """Hash of the rule tables and the settings the gate uses."""
    return _policy_hash((settings.calling_window_start, settings.calling_window_end, settings.dnc_registry_policy,
                         attempt_cap(settings), tuple(sorted(settings.crm_block_statuses)), settings.seller))[:16]


REGISTRY_DETAIL: dict[RegistryStatus, str] = {
    "clear": "not on the national do-not-call registry",
    "listed": "number is on the national do-not-call registry",
    "stale": f"the national registry file is more than {registry.MAX_AGE_DAYS} days old",
    "not_covered": "the national registry file does not cover this area code",
    "not_loaded": "no national registry file is loaded",
}


def _registry_check(status: RegistryStatus, settings: Settings) -> Check:
    check = Check("national_dnc", status == "clear", REGISTRY_DETAIL[status], permanent=status == "listed",
                  rule_source=f"{TCPA}(c)(2); 16 CFR 310.4(b)")
    if status == "not_loaded" and settings.dnc_registry_policy == "optional":
        check.enforced = False
        check.detail = f"NOT CHECKED: {check.detail}"
    return check


def _crm_check(ctx: GateContext, settings: Settings) -> Check:
    blocked = {s.upper() for s in settings.crm_block_statuses}
    source = "setting CRM_BLOCK_STATUSES"
    if (ctx.crm_status or "").upper() in blocked:
        return Check("crm_suppression", False, f"CRM status {ctx.crm_status} blocks calls", rule_source=source,
                     permanent=True)
    if not ctx.crm_known:
        return Check("crm_suppression", False, "CRM lookup failed; cannot rule out a blocking status",
                     enforced=ctx.mode == "phone", rule_source=source)
    return Check("crm_suppression", True, "no blocking CRM status", rule_source=source)


def check_call_allowed(lead: Lead, ctx: GateContext, settings: Settings) -> ComplianceResult:
    """Pure: no I/O and no clock."""
    phone = lead.phone or ""
    no_consent = consent.problem(ctx.consent, phone, settings.seller, ctx.now_utc)
    proof = ""
    if ctx.consent is not None:
        label = " (demo fixture)" if ctx.consent.demo_fixture else ""
        proof = f"express written consent captured {ctx.consent.captured_at:%Y-%m-%d}{label}"
    on_dnc = (normalize_phone(phone) or phone) in ctx.dnc_phones
    valid = bool(E164.fullmatch(phone))
    lost = location_problem(lead)
    cap = attempt_cap(settings)

    checks = [
        Check("consent", no_consent is None, no_consent or proof, permanent=True,
              rule_source=f"{TCPA}(a)(2), prior express written consent",
              ref=f"consent:{ctx.consent.id}" if ctx.consent else ""),
        Check("dnc", not on_dnc, "number is on do-not-call list" if on_dnc else "not on do-not-call list",
              permanent=True, rule_source=f"{TCPA}(d)"),
        _registry_check(ctx.registry_status, settings),
        Check("phone_format", valid, "valid E.164 number" if valid else f"invalid phone number '{phone}'",
              permanent=True, rule_source="E.164"),
        Check("location", lost is None, lost or f"{' or '.join(_states(lead))}: {', '.join(z.key for z in candidate_zones(lead))}",
              permanent=True, rule_source="product rule: calling hours need a known location"),
        _window_check(lead, ctx.now_utc, settings),
        Check("frequency_cap", ctx.attempts_24h < cap, f"{ctx.attempts_24h} of {cap} attempts used in the last 24 hours",
              rule_source=f"product rule for every state; {state_rules.RULES['FL'].source_url}"),
        Check("in_flight", not ctx.in_flight,
              "call already in progress" if ctx.in_flight else "no other call to this number in progress",
              rule_source="product rule"),
        _crm_check(ctx, settings),
    ]
    for check in checks:
        check.permanent = check.permanent and not check.passed
        if ctx.mode != "phone" and check.name in PHONE_ONLY:
            check.enforced = False
            check.detail = f"advisory: no phone call is placed; {check.detail}"
    return ComplianceResult(allowed=all(c.passed for c in checks if c.enforced), checks=checks,
                            policy_version=policy_version(settings))


def evaluate_lead(
    lead: Lead,
    settings: Settings,
    *,
    now: datetime,
    mode: str,
    crm_status: str | None = None,
    crm_known: bool = True,
) -> ComplianceResult:
    """Load the context from the database and run the gate. Synchronous, so it can share a step with the claim."""
    lead = with_known_states(lead)
    ctx = GateContext(
        now_utc=now,
        mode=mode,
        consent=consent.latest(lead.phone, settings.seller, lead.id),
        dnc_phones=frozenset(db.dnc_phones()),
        registry_status=registry.status(lead.phone, now),
        attempts_24h=db.attempts_since(lead.phone, now - timedelta(hours=24)),
        in_flight=db.in_flight(lead.phone, now),
        crm_status=crm_status,
        crm_known=crm_known,
    )
    return check_call_allowed(lead, ctx, settings)


def next_allowed_at(lead: Lead, settings: Settings, *, now: datetime, mode: str = "phone") -> datetime | None:
    """The next permitted UTC time within 14 days, or None if waiting does not help.

    A call in progress is ignored: nobody knows when it will end.
    """
    lead = with_known_states(lead)
    failed = {c.name for c in evaluate_lead(lead, settings, now=now, mode=mode).checks if c.enforced and not c.passed}
    if failed - TIME_CHECKS:
        return None
    after = now
    if "frequency_cap" in failed:
        cap = attempt_cap(settings)
        if cap == 0:
            return None
        with db.session_scope() as s:
            dialed = s.exec(select(db.Call.dialed_at)
                            .where(db.Call.phone == lead.phone, db.Call.mode == "phone",
                                   col(db.Call.dialed_at).is_not(None))
                            .order_by(col(db.Call.dialed_at).desc()).limit(cap)).all()
        after = max(now, dialed[-1] + timedelta(hours=24))  # when the cap-th newest attempt stops counting
    return next_window(lead, settings, after) if mode == "phone" else after
