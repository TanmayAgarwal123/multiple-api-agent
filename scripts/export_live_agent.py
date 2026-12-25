"""Writes the agent's prompt, tools and opt-out rules to netlify/live/rules.mjs, for the live call on the showcase.

Run from the project root: uv run python scripts/export_live_agent.py
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from leadagent import optout
from leadagent.agent.disclosure import GOODBYE, opening_text
from leadagent.agent.prompt import build_system_prompt
from leadagent.agent.tools import MAX_PLAUSIBLE_BILL, MIN_QUALIFYING_BILL, TOOL_SPECS
from leadagent.config import Settings
from leadagent.db import Lead
from leadagent.integrations.geo import US_STATE_CODES
from leadagent.integrations.solar import MAX_SYSTEM_KW

TARGET = Path(__file__).parent.parent / "netlify" / "live" / "rules.mjs"
NOTES = ("They pressed a button on this project's public demo page, so they may just be trying you out. "
         "The calendar, the booking and the advisor line are samples.")


def swap(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, f"the agent's wording changed: {old!r}"
    return text.replace(old, new)


def rules() -> dict[str, Any]:
    # Defaults only: nothing from .env may end up in a published file.
    s = Settings.model_construct()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    lead = Lead(name="there", phone="", source="demo page", notes=NOTES)
    prompt = build_system_prompt(SimpleNamespace(settings=s, lead=lead, tz="UTC", clock=lambda: now), now)
    prompt = swap(prompt, "- Name: there (call them there)", "- Name: unknown, so never use one")
    prompt = swap(prompt, "Thursday January 1 2026, 12:00 AM (UTC)", "{{now}}")
    return {
        "prompt": prompt,
        "opening": swap(opening_text(s, lead), " or press 9", ""),  # a web page has no keypad
        "goodbye": GOODBYE,
        "tools": [
            {"name": name, "description": spec["description"],
             "input_schema": {"type": "object", "properties": spec["properties"], "required": spec["required"]}}
            for name, spec in TOOL_SPECS.items()
        ],
        "optOut": [p.pattern for p in optout._PATTERNS],
        "orEver": optout._OR_EVER.pattern,
        "states": US_STATE_CODES,
        "serviceStates": s.service_states,
        "rate": s.electricity_rate_usd_per_kwh,
        "minBill": MIN_QUALIFYING_BILL,
        "maxBill": MAX_PLAUSIBLE_BILL,
        "maxKw": MAX_SYSTEM_KW,
        "model": s.anthropic_call_model,
    }


def rendered() -> str:
    return f"// Written by scripts/export_live_agent.py from the Python agent. Do not edit.\nexport default {json.dumps(rules(), indent=1)};\n"


if __name__ == "__main__":
    TARGET.write_text(rendered())
