"""Pre-dial compliance gate (TCPA-style): consent, DNC, number format, calling hours.

Every check is always evaluated (not short-circuited) so the dashboard can show
the full checklist for each attempt.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from leadagent.db import Lead

E164 = re.compile(r"^\+[1-9]\d{7,14}$")

# Primary timezone per US state, used when a lead has no explicit timezone.
STATE_TZ = {
    "AL": "America/Chicago", "AK": "America/Anchorage", "AZ": "America/Phoenix",
    "AR": "America/Chicago", "CA": "America/Los_Angeles", "CO": "America/Denver",
    "CT": "America/New_York", "DE": "America/New_York", "FL": "America/New_York",
    "GA": "America/New_York", "HI": "Pacific/Honolulu", "ID": "America/Boise",
    "IL": "America/Chicago", "IN": "America/Indiana/Indianapolis", "IA": "America/Chicago",
    "KS": "America/Chicago", "KY": "America/New_York", "LA": "America/Chicago",
    "ME": "America/New_York", "MD": "America/New_York", "MA": "America/New_York",
    "MI": "America/Detroit", "MN": "America/Chicago", "MS": "America/Chicago",
    "MO": "America/Chicago", "MT": "America/Denver", "NE": "America/Chicago",
    "NV": "America/Los_Angeles", "NH": "America/New_York", "NJ": "America/New_York",
    "NM": "America/Denver", "NY": "America/New_York", "NC": "America/New_York",
    "ND": "America/Chicago", "OH": "America/New_York", "OK": "America/Chicago",
    "OR": "America/Los_Angeles", "PA": "America/New_York", "RI": "America/New_York",
    "SC": "America/New_York", "SD": "America/Chicago", "TN": "America/Chicago",
    "TX": "America/Chicago", "UT": "America/Denver", "VT": "America/New_York",
    "VA": "America/New_York", "WA": "America/Los_Angeles", "WV": "America/New_York",
    "WI": "America/Chicago", "WY": "America/Denver", "DC": "America/New_York",
}  # fmt: skip


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


@dataclass
class ComplianceResult:
    allowed: bool
    checks: list[Check] = field(default_factory=list)

    @property
    def reason(self) -> str:
        return "; ".join(c.detail for c in self.checks if not c.passed)

    def as_dicts(self) -> list[dict]:
        return [asdict(c) for c in self.checks]


def resolve_timezone(lead: Lead) -> ZoneInfo | None:
    name = lead.timezone or STATE_TZ.get((lead.state or "").upper(), "")
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def check_call_allowed(
    lead: Lead,
    now_utc: datetime,
    dnc_phones: set[str],
    window: tuple[int, int] = (8, 21),
) -> ComplianceResult:
    checks: list[Check] = []

    checks.append(
        Check("consent", lead.consent, "prior express consent on file" if lead.consent else "no consent on file")
    )

    on_dnc = lead.phone in dnc_phones
    checks.append(Check("dnc", not on_dnc, "number is on do-not-call list" if on_dnc else "not on do-not-call list"))

    valid = bool(E164.match(lead.phone or ""))
    checks.append(
        Check("phone_format", valid, "valid E.164 number" if valid else f"invalid phone number '{lead.phone}'")
    )

    tz = resolve_timezone(lead)
    if tz is None:
        checks.append(Check("calling_window", False, "unknown timezone for lead; cannot verify calling hours"))
    else:
        local = now_utc.astimezone(tz)
        start, end = window
        ok = start <= local.hour < end
        detail = (
            f"lead local time {local:%H:%M} ({tz.key}) "
            + ("is within" if ok else "is outside")
            + f" {start:02d}:00-{end:02d}:00"
        )
        checks.append(Check("calling_window", ok, detail))

    return ComplianceResult(allowed=all(c.passed for c in checks), checks=checks)
