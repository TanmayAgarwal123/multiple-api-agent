import pytest
from fastapi.testclient import TestClient

from leadagent.server import create_app


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as c:
        yield c


def lead_id(client, name):
    return next(lead["id"] for lead in client.get("/api/leads").json() if lead["name"] == name)


def test_status_reports_mock_modes(client):
    s = client.get("/api/status").json()
    assert s["voice_ready"] is False
    assert set(s["integrations"].values()) == {"mock"}


def test_seeded_leads_have_compliance_preview(client):
    leads = {lead["name"]: lead for lead in client.get("/api/leads").json()}
    assert len(leads) == 5
    assert leads["James Carter"]["callable"] is False
    assert leads["Kevin Brooks"]["callable"] is False
    assert {c["name"] for c in leads["Maria Lopez"]["compliance"]} == {
        "consent", "dnc", "phone_format", "calling_window"}


def test_dnc_lead_is_blocked_and_logged(client):
    r = client.post("/api/calls", json={"lead_id": lead_id(client, "James Carter"), "mode": "phone"}).json()
    assert r["status"] == "blocked" and "do-not-call" in r["reason"]
    call = client.get(f"/api/calls/{r['call_id']}").json()
    assert call["status"] == "blocked"
    assert [e["kind"] for e in call["events"]] == ["compliance_check", "call_blocked"]


def test_allowed_call_without_voice_keys_fails_clearly(client, settings, monkeypatch):
    # Force the calling window open so the test is time-independent.
    monkeypatch.setattr(settings, "calling_window_start", 0)
    monkeypatch.setattr(settings, "calling_window_end", 24)
    r = client.post("/api/calls", json={"lead_id": lead_id(client, "Maria Lopez"), "mode": "browser"}).json()
    assert r["status"] == "failed" and "DEEPGRAM_API_KEY" in r["reason"]


def test_phone_call_without_twilio_fails_gracefully(client, settings, monkeypatch):
    monkeypatch.setattr(settings, "calling_window_start", 0)
    monkeypatch.setattr(settings, "calling_window_end", 24)
    monkeypatch.setattr(settings, "anthropic_api_key", "x")
    monkeypatch.setattr(settings, "deepgram_api_key", "x")
    monkeypatch.setattr(settings, "cartesia_api_key", "x")
    r = client.post("/api/calls", json={"lead_id": lead_id(client, "Maria Lopez"), "mode": "phone"}).json()
    assert r["status"] == "failed" and "browser" in r["reason"]
    kinds = [e["kind"] for e in client.get(f"/api/calls/{r['call_id']}").json()["events"]]
    assert kinds == ["compliance_check", "crm_lookup", "call_failed"]


def test_new_lead_and_unknown_routes(client):
    r = client.post("/api/leads", json={"name": "No TZ", "phone": "+12065550100"}).json()
    assert r["callable"] is False and r["local_time"] is None
    assert client.get("/api/calls/nope").status_code == 404
    assert client.post("/api/calls/nope/hangup").status_code == 404
    assert client.get("/recordings/nope.wav").status_code == 404


def test_dashboard_served(client):
    assert "SunPeak" in client.get("/").text


def test_dry_run_goes_end_to_end(client, settings, monkeypatch):
    import time

    monkeypatch.setattr(settings, "calling_window_start", 0)
    monkeypatch.setattr(settings, "calling_window_end", 24)
    monkeypatch.setattr(settings, "dry_run_pace_seconds", 0)
    r = client.post("/api/calls", json={"lead_id": lead_id(client, "Maria Lopez"), "mode": "simulated"}).json()
    assert r["status"] == "dialing"
    for _ in range(100):
        call = client.get(f"/api/calls/{r['call_id']}").json()
        if call["status"] in ("completed", "failed"):
            break
        time.sleep(0.05)
    assert call["status"] == "completed", call["delivery"]
    assert call["disposition"] == "qualified"
    assert call["facts"]["appointment"]["id"].startswith("mock-")
    assert len(call["transcript"]) >= 10
    kinds = [e["kind"] for e in call["events"]]
    assert kinds[0] == "compliance_check" and kinds[-1] == "postcall_finished"
