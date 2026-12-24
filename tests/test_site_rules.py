"""The showcase page must use the agent's current calling rules."""

import importlib.util
import json
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from leadagent.compliance import window_open
from leadagent.state_rules import DEFAULT_RULE, RULES, STATE_TIMEZONES

ROOT = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location("export_site_rules", ROOT / "scripts" / "export_site_rules.py")
export = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(export)


def test_exported_file_is_current():
    text = (ROOT / "site" / "assets" / "rules.js").read_text()
    assert json.loads(text.removeprefix("window.RULES=").rstrip(";\n")) == export.rules()


@pytest.mark.parametrize("state", sorted(STATE_TIMEZONES))
def test_page_and_gate_agree_on_every_hour(state, settings):
    row = export.rules()[state]
    zones = tuple(ZoneInfo(z) for z in STATE_TIMEZONES[state])
    for name, day in export.DAYS.items():
        for hour in range(24):
            now = datetime.combine(day, time(hour), zones[0])
            hours = row["hours"][name]
            page = bool(hours) and all(hours[0] <= hour + s < hours[1] for s in row["shift"])
            assert page == window_open(zones, {state: RULES.get(state, DEFAULT_RULE)}, now, settings), (name, hour)
