from datetime import UTC, datetime

import httpx
import pytest
import respx

from leadagent.integrations.base import IntegrationError
from leadagent.integrations.calendar import MockCalendar, speakable
from leadagent.integrations.geo import MockGeocoder, NominatimGeocoder
from leadagent.integrations.solar import PVWattsSolar, size_system
from leadagent.integrations.telephony import stream_twiml


def test_size_system_math():
    est = size_system(monthly_bill_usd=200, rate=0.30, kwh_per_kw=1600)
    assert est.annual_usage_kwh == 8000
    assert est.system_kw == 5.0
    assert est.annual_savings_usd == 2400
    assert est.offset_pct == 100


def test_size_system_caps_large_bills():
    est = size_system(monthly_bill_usd=2000, rate=0.30, kwh_per_kw=1600)
    assert est.system_kw == 15.0
    assert est.offset_pct < 100


def test_size_system_rejects_zero_bill():
    with pytest.raises(ValueError):
        size_system(0, 0.3, 1600)


@respx.mock
async def test_pvwatts_uses_api_yield():
    respx.get(PVWattsSolar.URL).mock(return_value=httpx.Response(200, json={"outputs": {"ac_annual": 1750.0}}))
    est = await PVWattsSolar("KEY", 0.30).estimate(33.4, -112.0, 150)
    assert est.kwh_per_kw == 1750
    assert est.annual_usage_kwh == 6000


@respx.mock
async def test_pvwatts_errors_raise_integration_error():
    respx.get(PVWattsSolar.URL).mock(return_value=httpx.Response(200, json={"errors": ["bad lat"]}))
    with pytest.raises(IntegrationError, match="bad lat"):
        await PVWattsSolar("KEY", 0.30).estimate(999, 0, 150)


@respx.mock
async def test_http_500_is_retried_then_raises():
    route = respx.get(PVWattsSolar.URL).mock(return_value=httpx.Response(503))
    with pytest.raises(IntegrationError, match="503"):
        await PVWattsSolar("KEY", 0.30).estimate(33.4, -112.0, 150)
    assert route.call_count == 2


@respx.mock
async def test_nominatim_parses_state():
    respx.get(NominatimGeocoder.URL).mock(return_value=httpx.Response(200, json=[{
        "lat": "33.4", "lon": "-112.0", "display_name": "123 Main St, Phoenix, Arizona",
        "address": {"state": "Arizona", "postcode": "85004"},
    }]))
    r = await NominatimGeocoder().geocode("123 Main St Phoenix")
    assert r.state == "AZ" and r.postcode == "85004"


async def test_mock_geocoder_is_deterministic():
    g = MockGeocoder()
    a, b = await g.geocode("12 Oak Ave, Austin, Texas"), await g.geocode("12 Oak Ave, Austin, Texas")
    assert a == b and a.state == "TX"
    assert await g.geocode("nowhere") is None


async def test_mock_calendar_slots_and_double_booking():
    cal = MockCalendar()
    now = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)  # Monday
    slots = await cal.slots("America/Phoenix", now=now)
    assert slots and speakable(slots[0], "America/Phoenix") == "Tuesday, December 8 at 10:00 AM"
    await cal.book(slots[0], "Maria", "m@example.com", "America/Phoenix")
    with pytest.raises(IntegrationError):
        await cal.book(slots[0], "Other", "o@example.com", "America/Phoenix")
    assert slots[0] not in await cal.slots("America/Phoenix", now=now)


def test_stream_twiml_escapes():
    xml = stream_twiml("wss://x.ngrok.app/ws/twilio", 'a"b')
    import xml.etree.ElementTree as ET

    param = ET.fromstring(xml).find("./Connect/Stream/Parameter")
    assert param.get("value") == 'a"b'
    assert 'url="wss://x.ngrok.app/ws/twilio"' in xml
