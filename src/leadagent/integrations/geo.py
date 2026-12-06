"""Address verification: OpenStreetMap Nominatim (free, no key) or a mock."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from leadagent.integrations.base import request_json

US_STATE_CODES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH",
    "new jersey": "NJ", "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA",
    "rhode island": "RI", "south carolina": "SC", "south dakota": "SD", "tennessee": "TN",
    "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY", "district of columbia": "DC",
}  # fmt: skip


@dataclass
class GeoResult:
    lat: float
    lon: float
    formatted: str
    state: str  # two-letter code, "" if unknown
    postcode: str = ""


class NominatimGeocoder:
    mode = "live"
    URL = "https://nominatim.openstreetmap.org/search"

    async def geocode(self, address: str) -> GeoResult | None:
        data = await request_json(
            "nominatim",
            "GET",
            self.URL,
            params={"q": address, "format": "jsonv2", "addressdetails": 1, "limit": 1, "countrycodes": "us"},
        )
        if not data:
            return None
        hit = data[0]
        addr = hit.get("address", {})
        state = US_STATE_CODES.get(addr.get("state", "").lower(), "")
        return GeoResult(
            lat=float(hit["lat"]),
            lon=float(hit["lon"]),
            formatted=hit.get("display_name", address),
            state=state,
            postcode=addr.get("postcode", ""),
        )


class MockGeocoder:
    """Deterministic fake: finds a state name/code in the text, else Phoenix, AZ."""

    mode = "mock"

    async def geocode(self, address: str) -> GeoResult | None:
        text = address.lower()
        if not text.strip() or "nowhere" in text:
            return None
        words = f" {text.replace(',', ' ')} "
        state = next((code for name, code in US_STATE_CODES.items() if name in text), "") or next(
            (code for code in US_STATE_CODES.values() if f" {code.lower()} " in words), "AZ"
        )
        h = int(hashlib.sha1(text.encode()).hexdigest()[:6], 16)
        return GeoResult(lat=33.45 + (h % 100) / 1000, lon=-112.07 - (h % 77) / 1000,
                         formatted=f"{address.strip()} (mock geocode)", state=state)
