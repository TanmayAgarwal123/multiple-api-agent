"""CSV import and the signed intake webhook."""

import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlmodel import select

from leadagent import db, intake, suppression
from leadagent.campaign import Campaign, CampaignItem
from leadagent.compliance import evaluate_lead
from leadagent.consent import ConsentRecord

NOW = datetime(2026, 12, 7, 17, 0, tzinfo=UTC)
HEADER = ",".join(intake.CSV_COLUMNS) + "\n"
CONSENT = "I agree,2026-12-01T10:00:00-07:00,https://x.example/form,yes,yes"
SECRET = "intake-secret"


@pytest.fixture
def campaign(database) -> Campaign:
    with db.write_session() as s:
        c = Campaign(name="Test")
        s.add(c)
    return c


def rows_of(table) -> list:
    with db.session_scope() as s:
        return list(s.exec(select(table)))


# ---------------------------------------------------------------------- CSV
def test_import_reports_each_row(campaign, settings):
    raw = HEADER + (
        f'Good,(602) 555-0142,g@example.com,"1 Main St, Phoenix",az,{CONSENT}\n'
        f"Bad phone,12345,,,AZ,{CONSENT}\n"
        f"Same number,+16025550142,,,AZ,{CONSENT}\n"
        "No consent,602-555-0143,,,AZ,,,,,\n"
    )
    report = intake.import_csv(campaign.id, raw.encode(), settings, NOW)
    assert [(r["row"], r["status"]) for r in report["rows"]] == [
        (2, "queued"), (3, "error"), (4, "duplicate"), (5, "not_queued")]
    assert [report[k] for k in ("queued", "not_queued", "duplicate", "error")] == [1, 1, 1, 1]
    assert "12345" in report["rows"][1]["detail"] and report["rows"][3]["detail"] == "no written consent"
    assert [(lead.phone, lead.state) for lead in rows_of(db.Lead)] == [("+16025550142", "AZ"), ("+16025550143", "AZ")]
    (item,), (rec,) = rows_of(CampaignItem), rows_of(ConsentRecord)
    assert (item.phone, item.next_at) == ("+16025550142", NOW)
    assert (rec.text, rec.seller, rec.captured_at) == ("I agree", "SunPeak Solar", datetime(2026, 12, 1, 17, tzinfo=UTC))
    # The same file again changes nothing.
    again = intake.import_csv(campaign.id, raw.encode(), settings, NOW)
    assert again["queued"] == 0 and len(rows_of(db.Lead)) == 2 and len(rows_of(CampaignItem)) == 1


@pytest.mark.parametrize(("consent", "detail"), [
    ("I agree,2026-12-01T10:00:00,https://x.example,yes,yes", "offset"),
    ("I agree,2027-12-01T10:00:00Z,https://x.example,yes,yes", "future"),
    ("I agree,,https://x.example,yes,yes", "captured_at"),
    ("I agree,2026-12-01T10:00:00Z,,yes,yes", "source URL"),
    ("I agree,2026-12-01T10:00:00Z,https://x.example,,yes", "AI-voice"),
    ("I agree,2026-12-01T10:00:00Z,https://x.example,yes,no", "condition of purchase"),
    ("I agree,2026-12-01T10:00:00Z,https://x.example,maybe,yes", "ai_voice_disclosed"),
])
def test_incomplete_consent_is_stored_as_a_lead_only(campaign, settings, consent, detail):
    report = intake.import_csv(campaign.id, f"{HEADER}Ann,6025550142,,,AZ,{consent}\n".encode(), settings, NOW)
    assert report["rows"][0]["status"] == "not_queued" and detail in report["rows"][0]["detail"]
    assert len(rows_of(db.Lead)) == 1 and not rows_of(CampaignItem) and not rows_of(ConsentRecord)


def test_missing_state_and_suppressed_numbers_are_not_queued(campaign, settings):
    suppression.suppress("+16025550143", "asked", "test")
    raw = f"{HEADER}A,6025550142,,,,{CONSENT}\nB,6025550143,,,AZ,{CONSENT}\nC,6025550144,,,AZ\n"
    details = [r["detail"] for r in intake.import_csv(campaign.id, raw.encode(), settings, NOW)["rows"]]
    assert "state is missing" in details[0] and "do-not-call" in details[1] and "columns" in details[2]
    assert not rows_of(CampaignItem)


@pytest.mark.parametrize(("raw", "message"), [
    (b"name,phone\nA,6025550142\n", "missing columns: email"),
    (b"", "missing columns"),
    (b"\xff\xfe\x00", "UTF-8"),
    (HEADER.encode() + b"x\n" * 10_001, "10000 rows"),
    (b"x" * (intake.MAX_CSV_BYTES + 1), "5 MB"),
])
def test_unusable_file(campaign, settings, raw, message):
    with pytest.raises(ValueError, match=message):
        intake.import_csv(campaign.id, raw, settings, NOW)


def test_example_file(campaign, settings):
    raw = (Path(__file__).parent.parent / "examples" / "leads.csv").read_bytes()
    report = intake.import_csv(campaign.id, raw, settings, NOW)
    assert [r["status"] for r in report["rows"]] == ["not_queued"] * 3 + ["error", "duplicate", "not_queued"]
    assert all("example data" in r["detail"] for r in report["rows"][:3])
    assert not rows_of(ConsentRecord)
    real = intake.import_csv(campaign.id, raw.replace(b"EXAMPLE DATA: ", b""), settings, NOW)
    assert [r["status"] for r in real["rows"]] == ["queued"] * 3 + ["error", "duplicate", "not_queued"]


def test_a_different_state_for_a_known_number_narrows_the_hours(campaign, settings):
    settings.dnc_registry_policy = "optional"
    for state in ("NY", "CA", "CA"):
        intake.import_csv(campaign.id, f"{HEADER}Ann,6025550142,,,{state},{CONSENT}\n".encode(), settings, NOW)
    (lead,) = rows_of(db.Lead)
    assert (lead.state, lead.other_states) == ("NY", ["CA"])
    r = evaluate_lead(lead, settings, now=datetime(2026, 3, 3, 14, 30, tzinfo=UTC), mode="phone")  # 06:30 in California
    assert "calling_window" in {c.name for c in r.checks if not c.passed}


def test_consent_from_before_an_opt_out_is_not_queued(campaign, settings):
    suppression.suppress("+16025550142", "asked", "test", now=NOW)
    with db.write_session() as s:  # lifted since
        s.delete(s.get(db.DncEntry, "+16025550142"))
    report = intake.import_csv(campaign.id, f"{HEADER}Ann,6025550142,,,AZ,{CONSENT}\n".encode(), settings, NOW)
    assert report["rows"][0]["status"] == "not_queued" and "before the opt-out" in report["rows"][0]["detail"]


def test_import_route_limits(auth_client):
    created = auth_client.post("/api/campaigns", json={"name": "x"}).json()
    url = f"/api/campaigns/{created['id']}/import"
    assert auth_client.post(url, files={"file": ("a.csv", b"name\nA\n")}).status_code == 422
    assert auth_client.post(url, files={"file": ("a.csv", b"x" * (intake.MAX_CSV_BYTES + 1))}).status_code == 413
    assert auth_client.post("/api/campaigns/99/import", files={"file": ("a.csv", b"")}).status_code == 404


# ------------------------------------------------------------------ webhook
@pytest.fixture
def send(auth_client, settings, frozen_clock):
    settings.intake_secret, settings.dry_run_pace_seconds, settings.campaign_tick_seconds = SECRET, 0, 0.02
    created = auth_client.post("/api/campaigns", json={"name": "Web", "mode": "simulated"}).json()
    auth_client.post(f"/api/campaigns/{created['id']}/start")

    def run(change: dict | None = None, *, age: int = 0, secret: str = SECRET, campaign_id: int = created["id"], **headers):
        body = json.dumps({"event_id": "e1", "name": "Wes", "phone": "6025550177", "state": "AZ", "consent": {
            "text": "I agree", "source_url": "https://x.example", "captured_at": "2026-12-07T16:59:00Z",
            "ai_voice_disclosed": True, "not_condition_of_purchase": True}, **(change or {})}).encode()
        ts = str(int(frozen_clock().timestamp()) - age)
        signed = {"X-Intake-Timestamp": ts, "X-Intake-Signature": intake.sign(secret, ts, body), "Authorization": ""}
        return auth_client.post(f"/api/intake/{campaign_id}", content=body, headers={**signed, **headers})

    return run


def wes() -> list[db.Lead]:
    return [lead for lead in rows_of(db.Lead) if lead.name == "Wes"]


def test_signed_lead_is_called_at_once_and_only_once(send):
    first = send()
    assert first.status_code == 200 and first.json()["status"] == "queued"
    assert send().json() == first.json()  # the same event again
    assert len(wes()) == 1
    deadline = time.monotonic() + 5
    while not (calls := rows_of(db.Call)) and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.2)
    assert [c.lead_id for c in rows_of(db.Call)] == [wes()[0].id] and calls[0].status != db.CallStatus.BLOCKED


def test_rejected_requests_leave_no_lead(send, settings):
    ts = str(int(NOW.timestamp()))
    assert send(secret="wrong").status_code == 401
    assert send(**{"X-Intake-Signature": ""}).status_code == 401
    assert send(**{"X-Intake-Timestamp": str(int(ts) - 1)}).status_code == 401  # the timestamp is signed too
    assert send(age=301).status_code == send(age=-301).status_code == 401
    assert send({"phone": "123"}).status_code == 422
    assert send({"surprise": 1}).status_code == 422
    assert send({"name": "x" * 70_000}).status_code == 413
    assert send(campaign_id=99).status_code == 404
    settings.intake_secret = ""
    assert send(secret="").status_code == 503
    assert wes() == []
    settings.intake_secret = SECRET
    assert send(age=300).status_code == 200


def test_lead_without_consent_is_stored_but_not_called(send):
    assert send({"consent": None}).json()["status"] == "not_queued"
    assert len(wes()) == 1 and rows_of(CampaignItem) == []
