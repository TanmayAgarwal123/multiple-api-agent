import json
from datetime import UTC, datetime

import httpx
import pytest
import respx

from leadagent.config import Settings
from leadagent.integrations.base import IntegrationError, request_json
from leadagent.integrations.calendar import MockCalendar, speakable
from leadagent.integrations.crm import HubSpotCrm
from leadagent.integrations.geo import MockGeocoder, NominatimGeocoder
from leadagent.integrations.notify import ResendEmail
from leadagent.integrations.solar import MockSolar, PVWattsSolar, size_system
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
    xml = stream_twiml("wss://x.ngrok.app/ws/twilio", 'a"b', "t<k")
    import xml.etree.ElementTree as ET

    params = {p.get("name"): p.get("value") for p in ET.fromstring(xml).iterfind("./Connect/Stream/Parameter")}
    assert params == {"call_id": 'a"b', "stream_token": "t<k"}
    assert 'url="wss://x.ngrok.app/ws/twilio"' in xml


URL = "https://api.example.com/x"


@respx.mock
async def test_retry_keeps_the_authorization_header():
    route = respx.post(URL).mock(side_effect=[httpx.Response(503), httpx.Response(200, json={"id": 1})])
    headers = {"Authorization": "Bearer secret"}
    assert await request_json("x", "POST", URL, headers=headers, idempotent=True) == {"id": 1}
    assert [c.request.headers["Authorization"] for c in route.calls] == ["Bearer secret"] * 2


@pytest.mark.parametrize("failure, sent", [
    (httpx.Response(503), 1), (httpx.ReadTimeout("slow"), 1),  # may have been processed
    (httpx.ConnectError("refused"), 2), (httpx.ConnectTimeout("slow"), 2),  # nothing was sent
])
@respx.mock
async def test_post_is_repeated_only_if_nothing_was_sent(failure, sent):
    route = respx.post(URL).mock(side_effect=[failure] * 2)
    with pytest.raises(IntegrationError):
        await request_json("x", "POST", URL, json={})
    assert route.call_count == sent


@respx.mock
async def test_client_errors_are_not_repeated():
    route = respx.get(URL).mock(return_value=httpx.Response(401))
    with pytest.raises(IntegrationError, match="401"):
        await request_json("x", "GET", URL)
    assert route.call_count == 1


@respx.mock
async def test_hubspot_lookup_matches_email_or_phone():
    def contact(contact_id, email, status):
        return {"id": contact_id, "properties": {"email": email, "hs_lead_status": status}}

    results = {"results": [contact("1", "other@example.com", "UNQUALIFIED"), contact("2", "Maria@example.com", None)]}
    route = respx.post(f"{HubSpotCrm.BASE}/crm/v3/objects/contacts/search").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json=results)])
    rec = await HubSpotCrm("token").lookup("maria@example.com", "+16025550142")
    assert (rec.id, rec.status, rec.other_statuses) == ("2", "NEW", ("UNQUALIFIED",))
    groups = json.loads(route.calls.last.request.content)["filterGroups"]  # HubSpot joins groups with OR
    assert [g["filters"][0]["value"] for g in groups] == ["maria@example.com", "+16025550142"]


@respx.mock
async def test_hubspot_note_is_never_posted_twice():
    base = f"{HubSpotCrm.BASE}/crm/v3/objects"
    respx.post(f"{base}/contacts/search").mock(return_value=httpx.Response(200, json={
        "results": [{"id": "1", "properties": {}}]}))
    respx.patch(f"{base}/contacts/1").mock(return_value=httpx.Response(200, json={}))
    note = respx.post(f"{base}/notes").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(IntegrationError):
        await HubSpotCrm("token").sync({"name": "Maria", "phone": "+16025550142"}, "qualified", "note")
    assert note.call_count == 1


@respx.mock
async def test_resend_email_is_repeated_with_its_idempotency_key():
    route = respx.post("https://api.resend.com/emails").mock(
        side_effect=[httpx.ReadTimeout("slow"), httpx.Response(200, json={"id": "e1"})])
    assert await ResendEmail("key", "a@b.c").send("to@b.c", "s", "<p>", None, idempotency_key="call1-email") == "e1"
    assert [c.request.headers["Idempotency-Key"] for c in route.calls] == ["call1-email"] * 2


async def test_an_explicit_rate_is_never_replaced_by_the_default():
    with pytest.raises(ValueError, match="rate"):
        await MockSolar(0.30).estimate(33.45, -112.07, 200.0, 0.0)
    assert (await MockSolar(0.30).estimate(33.45, -112.07, 200.0, 0.15)).annual_usage_kwh == 16_000


@pytest.mark.parametrize("bad", [{"electricity_rate_usd_per_kwh": 0},
                                 {"state_electricity_rates": {"AZ": {"usd_per_kwh": 0, "source": "https://x"}}}])
def test_a_zero_electricity_rate_is_refused(bad):
    with pytest.raises(ValueError, match="greater than 0"):
        Settings(_env_file=None, **bad)
