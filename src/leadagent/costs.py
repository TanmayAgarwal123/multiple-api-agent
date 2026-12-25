"""What each call cost, by service: usage measured on the call times public list prices.

An estimate of the bill, not the bill: free credits, plan discounts, taxes, the monthly number rental and a
transfer's second leg are not in it. Nothing is stored for services that were not used, so mock calls have no cost.
"""

from __future__ import annotations

import math
from typing import Any

from loguru import logger

from leadagent import db

PRICES_AS_OF = "2026-12-24"
SOURCES = {
    "deepgram": "https://deepgram.com/pricing",
    "claude": "https://platform.claude.com/docs/en/about-claude/pricing",
    "cartesia": "https://cartesia.ai/pricing",
    "twilio": "https://www.twilio.com/en-us/voice/pricing/us",
}

# US dollars. Deepgram: pay-as-you-go streaming, labelled promotional with no end date. Billed per second.
DEEPGRAM_PER_MIN = {"nova-3": 0.0048, "flux-general-en": 0.0065}
DEEPGRAM_KEYTERM_PER_MIN = {"nova-3": 0.0013}  # the price page does not list this add-on for Flux
# Per million tokens: input, cache write (5 minutes), cache read, output. Haiku: prompts up to 100,000 tokens,
# far above what a call limited to ten minutes reaches.
# These are Anthropic's own prices, also used for Bedrock: AWS sets its prices itself, and adds 10% for requests kept
# in one region.
CLAUDE_PER_MTOK = {
    "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50),
    "claude-sonnet-5-5": (2.00, 2.50, 0.10, 10.00),
    "claude-sonnet-5-6": (2.00, 2.50, 0.10, 10.00),
}
CARTESIA_PER_CHAR = 5 / 100_000  # the Pro plan's $5 for 100,000 credits, one credit per character
TWILIO_CALL_PER_MIN = 0.0140
TWILIO_STREAM_PER_MIN = 0.0044
TWILIO_MACHINE_DETECTION = 0.0075

TOKENS = ("input", "cache_write", "cache_read", "output")


def _by_prefix(table: dict[str, Any], model: str) -> Any:
    """Prices for a model or a dated version of it (flux-general-en-v1.5)."""
    return next((price for name, price in table.items() if model.startswith(name)), None)


def price(usage: dict[str, Any]) -> tuple[dict[str, float], list[str]]:
    """Dollars per service, and the models there is no price for (never silently free)."""
    usd: dict[str, float] = {}
    unknown: list[str] = []
    for model, seconds in usage.get("deepgram", {}).items():
        rate = _by_prefix(DEEPGRAM_PER_MIN, model)
        if rate is None:
            unknown.append(model)
            continue
        rate += _by_prefix(DEEPGRAM_KEYTERM_PER_MIN, model) or 0
        usd["deepgram"] = usd.get("deepgram", 0) + seconds / 60 * rate
    for model, tokens in usage.get("claude", {}).items():
        rates = CLAUDE_PER_MTOK.get(model.removeprefix("anthropic."))  # the prefix Bedrock adds
        if rates is None:
            unknown.append(model)
            continue
        cost = sum(tokens.get(kind, 0) * rate for kind, rate in zip(TOKENS, rates, strict=True)) / 1e6
        usd["claude"] = usd.get("claude", 0) + cost
    if characters := usage.get("cartesia", {}).get("characters"):
        usd["cartesia"] = characters * CARTESIA_PER_CHAR
    if twilio := usage.get("twilio"):
        # Twilio bills whole minutes.
        usd["twilio"] = (math.ceil(twilio.get("call_seconds", 0) / 60) * TWILIO_CALL_PER_MIN
                         + math.ceil(twilio.get("stream_seconds", 0) / 60) * TWILIO_STREAM_PER_MIN
                         + twilio.get("machine_detections", 0) * TWILIO_MACHINE_DETECTION)
    return {name: round(value, 6) for name, value in usd.items()}, unknown


def event(cost: dict[str, Any]) -> dict[str, Any]:
    """The data of a `cost` event."""
    return {k: cost[k] for k in ("usd", "total_usd", "unpriced", "prices_as_of")}


def _merge(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    merged = dict(old)
    for key, value in new.items():
        merged[key] = _merge(merged.get(key, {}), value) if isinstance(value, dict) else merged.get(key, 0) + value
    return merged


def add(call_id: str, usage: dict[str, Any], *, once: str = "") -> dict[str, Any] | None:
    """Add usage to a call and price it again. Returns the stored cost, or None if nothing was added.

    `once` names usage that may be reported twice (a repeated webhook); only the first report counts.
    A failure here is logged and never disturbs the call.
    """
    if not usage:
        return None
    try:
        with db.write_session() as s:
            call = s.get_one(db.Call, call_id)
            cost = dict(call.cost or {})
            seen = cost.get("seen", [])
            if once and once in seen:
                return None
            merged = _merge(cost.get("usage", {}), usage)
            usd, unknown = price(merged)
            call.cost = {"usage": merged, "usd": usd, "total_usd": round(sum(usd.values()), 6),
                         "unpriced": unknown, "prices_as_of": PRICES_AS_OF, "seen": [*seen, once] if once else seen}
            return call.cost
    except Exception:
        logger.exception(f"[{call_id}] could not record the cost")
        return None
