"""Writes the agent's calling rules to site/assets/rules.js, so the showcase uses the same table as the gate.

Run from the project root: uv run python scripts/export_site_rules.py
"""

import json
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from leadagent.state_rules import DEFAULT_RULE, RULES, STATE_TIMEZONES, StateRule, is_federal_holiday

DAYS = {"weekday": date(2026, 12, 16), "sunday": date(2026, 12, 20), "christmas": date(2026, 12, 25)}


def hours(rule: StateRule, day: date) -> list[int] | None:
    """[start, end) inside the federal 8 to 21, or None when no calls are allowed that day."""
    window = rule.sunday if day.weekday() == 6 else (rule.start, rule.end)
    if window is None or (not rule.holidays_allowed and is_federal_holiday(day)):
        return None
    assert all(t.minute == 0 for t in window), "the page works in whole hours"
    return [max(window[0].hour, 8), min(window[1].hour, 21)]


def offset(zone: str, day: date) -> int:
    delta = datetime.combine(day, time(12), ZoneInfo(zone)).utcoffset()
    assert delta is not None
    return int(delta.total_seconds() // 3600)


def rules() -> dict[str, dict]:
    day = DAYS["weekday"]
    return {
        state: {
            "level": (rule := RULES.get(state, DEFAULT_RULE)).source_level,
            "hours": {name: hours(rule, d) for name, d in DAYS.items()},
            # Hours each timezone of the state is ahead of its main one, in December.
            "shift": sorted({offset(z, day) - offset(zones[0], day) for z in zones}),
        }
        for state, zones in sorted(STATE_TIMEZONES.items())
    }


if __name__ == "__main__":
    target = Path(__file__).parent.parent / "site" / "assets" / "rules.js"
    target.write_text(f"window.RULES={json.dumps(rules(), separators=(',', ':'))};\n")
