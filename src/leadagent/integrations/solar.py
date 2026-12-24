"""Solar savings estimate from NREL PVWatts v8 (free API; DEMO_KEY works)."""

from __future__ import annotations

from dataclasses import dataclass

from leadagent.integrations.base import IntegrationError, request_json

MAX_SYSTEM_KW = 15.0


@dataclass
class SolarEstimate:
    system_kw: float
    annual_production_kwh: int
    annual_usage_kwh: int
    annual_savings_usd: int
    offset_pct: int
    kwh_per_kw: int  # site yield, from PVWatts


def size_system(monthly_bill_usd: float, rate: float, kwh_per_kw: float) -> SolarEstimate:
    """Size a system to offset ~100% of usage (capped), and compute savings."""
    if monthly_bill_usd <= 0:
        raise ValueError("monthly bill must be positive")
    if rate <= 0:
        raise ValueError("the electricity rate must be positive")
    usage = monthly_bill_usd * 12 / rate
    system_kw = min(round(usage / kwh_per_kw, 1), MAX_SYSTEM_KW)
    production = system_kw * kwh_per_kw
    offset = min(production / usage, 1.0)
    return SolarEstimate(
        system_kw=system_kw,
        annual_production_kwh=round(production),
        annual_usage_kwh=round(usage),
        annual_savings_usd=round(min(production, usage) * rate),
        offset_pct=round(offset * 100),
        kwh_per_kw=round(kwh_per_kw),
    )


class PVWattsSolar:
    mode = "live"
    URL = "https://developer.nlr.gov/api/pvwatts/v8.json"

    def __init__(self, api_key: str, rate: float):
        self.api_key, self.rate = api_key, rate

    async def kwh_per_kw(self, lat: float, lon: float) -> float:
        data = await request_json(
            "nrel_pvwatts",
            "GET",
            self.URL,
            params={
                "api_key": self.api_key, "lat": lat, "lon": lon, "system_capacity": 1,
                "azimuth": 180, "tilt": 20, "array_type": 1, "module_type": 0, "losses": 14,
            },
        )
        if data.get("errors"):
            raise IntegrationError("nrel_pvwatts", "; ".join(data["errors"]))
        return float(data["outputs"]["ac_annual"])

    async def estimate(
        self, lat: float, lon: float, monthly_bill_usd: float, rate: float | None = None
    ) -> SolarEstimate:
        """`rate` (USD per kWh) replaces the default rate."""
        return size_system(monthly_bill_usd, self.rate if rate is None else rate, await self.kwh_per_kw(lat, lon))


class MockSolar:
    mode = "mock"

    def __init__(self, rate: float):
        self.rate = rate

    async def estimate(
        self, lat: float, lon: float, monthly_bill_usd: float, rate: float | None = None
    ) -> SolarEstimate:
        # Sun-belt-ish yield that falls off with latitude.
        kwh_per_kw = max(1100.0, 1900.0 - (abs(lat) - 25) * 30)
        return size_system(monthly_bill_usd, self.rate if rate is None else rate, kwh_per_kw)
