"""Consent records, suppression, the seed fixtures and their API."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import select

from leadagent import audit, campaign, consent, db, suppression
from leadagent.audit import AuditEntry
from leadagent.campaign import Campaign, CampaignItem
from leadagent.compliance import evaluate_lead
from leadagent.consent import ConsentInput, ConsentRecord
from leadagent.seed import seed

PHONE = "+16025550142"
NOW = datetime(2026, 12, 7, 17, 0, tzinfo=UTC)


def given(**kw) -> ConsentInput:
    return ConsentInput(**{
        "phone": PHONE, "seller": "SunPeak Solar", "text": "I agree to AI calls", "source_url": "https://x.example/form",
        "captured_at": NOW - timedelta(days=1), "ai_voice_disclosed": True, "not_condition_of_purchase": True, **kw})


@pytest.fixture
def people(database, settings) -> list[db.Lead]:
    settings.dnc_registry_policy = "optional"
    with db.write_session() as s:
        both = [db.Lead(name=n, phone=PHONE, state="AZ") for n in ("Maria", "Marco")]
        s.add_all(both)
    return both


def consent_check(lead, settings, now=NOW):
    return evaluate_lead(lead, settings, now=now, mode="phone").checks[0]


def entries(kind: str) -> list[dict]:
    with db.session_scope() as s:
        found = s.exec(select(AuditEntry).where(AuditEntry.kind == kind).order_by(AuditEntry.seq)).all()
    return [json.loads(e.data) for e in found]


def test_complete_record_satisfies_the_gate(people, settings):
    assert "no written consent" in consent_check(people[0], settings).detail
    rec = consent.record(people[0].id, given(), now=NOW)
    assert consent.current(PHONE, "SunPeak Solar", NOW).id == rec.id
    check = consent_check(people[0], settings)
    assert check.passed and check.ref == f"consent:{rec.id}"
    assert evaluate_lead(people[0], settings, now=NOW, mode="phone").allowed
    assert entries("consent_recorded") == [{"consent_id": rec.id, "lead_id": people[0].id, "seller": "SunPeak Solar",
                                            "evidence_sha256": rec.evidence_sha256}]


@pytest.mark.parametrize(("change", "reason"), [
    ({"text": "  "}, "no consent text"),
    ({"source_url": ""}, "no source URL"),
    ({"ai_voice_disclosed": False}, "AI-voice"),
    ({"not_condition_of_purchase": False}, "condition of purchase"),
    ({"type": "verbal"}, "not express written"),
    ({"seller": "Other Solar"}, "another seller"),
    ({"phone": "+16025550199"}, "different phone number"),
])
def test_insufficient_record_blocks_with_its_reason(people, settings, change, reason):
    consent.record(people[0].id, given(**change), now=NOW)
    check = consent_check(people[0], settings)
    assert not check.passed and reason in check.detail
    assert consent.current(PHONE, "SunPeak Solar", NOW) is None


def test_future_capture_is_rejected_and_never_counts(people, settings):
    with pytest.raises(ValueError, match="future"):
        consent.record(people[0].id, given(captured_at=NOW + timedelta(seconds=1)), now=NOW)
    with pytest.raises(ValueError, match="offset"):
        consent.record(people[0].id, given(captured_at=datetime(2026, 1, 1)), now=NOW)
    with pytest.raises(KeyError):
        consent.record(999, given(), now=NOW)
    assert entries("consent_recorded") == []
    consent.record(people[0].id, given(), now=NOW)
    early = consent_check(people[0], settings, now=NOW - timedelta(days=2))
    assert not early.passed and "future" in early.detail


def test_changing_the_phone_number_invalidates_consent(people, settings):
    consent.record(people[0].id, given(), now=NOW)
    moved = people[0].model_copy(update={"phone": "+16025550177"})
    check = consent_check(moved, settings)
    assert not check.passed and "different phone number" in check.detail


def test_a_newer_correction_replaces_an_older_record(people, settings):
    consent.record(people[0].id, given(), now=NOW)
    consent.record(people[0].id, given(ai_voice_disclosed=False), now=NOW)
    assert not consent_check(people[0], settings).passed


# -------------------------------------------------------------- suppression
def queue(people) -> None:
    with db.write_session() as s:
        for lead in people:  # one campaign each: a campaign holds a number once
            c = Campaign(name=lead.name, status="running")
            s.add(c)
            s.flush()
            campaign.enqueue(s, c, lead, NOW)


def test_suppress_covers_every_lead_with_the_number(people, settings):
    for lead in people:
        consent.record(lead.id, given(), now=NOW)
    queue(people)
    assert suppression.suppress(PHONE, "stop calling", "transcript", "call9", now=NOW) is True
    assert suppression.suppress("(602) 555-0142", "again", "dashboard", now=NOW) is False
    for lead in people:
        r = evaluate_lead(lead, settings, now=NOW, mode="phone")
        assert {c.name for c in r.checks if c.permanent} == {"consent", "dnc"}
        assert "revoked" in r.reason
    with db.session_scope() as s:
        records = s.exec(select(ConsentRecord)).all()
        items = s.exec(select(CampaignItem)).all()
    assert [(r.revoked_at, r.revoke_reason) for r in records] == [(NOW, "stop calling")] * 2
    assert [i.status for i in items] == ["suppressed"] * 2 and all("opted out" in i.reason for i in items)
    assert entries("suppressed") == [
        {"reason": "stop calling", "source": "transcript", "consents_revoked": 2, "items_cancelled": 2}]
    assert len(entries("consent_revoked")) == 2


def test_failed_audit_write_keeps_the_opt_out_and_nothing_else(people, settings, monkeypatch):
    consent.record(people[0].id, given(), now=NOW)
    queue(people)
    with monkeypatch.context() as m:
        real = audit.append

        def fail(kind, **kw):
            if kind == "suppressed":
                raise RuntimeError("disk full")
            return real(kind, **kw)

        m.setattr(audit, "append", fail)
        with pytest.raises(RuntimeError, match="disk full"):
            suppression.suppress(PHONE, "stop", "tool", now=NOW)
    assert db.dnc_phones() == {PHONE}
    assert not evaluate_lead(people[0], settings, now=NOW, mode="phone").allowed
    assert entries("consent_revoked") == []
    with db.session_scope() as s:
        assert s.exec(select(ConsentRecord)).one().revoked_at is None
        assert {i.status for i in s.exec(select(CampaignItem))} == {"queued"}
    # Asking again finishes the job.
    assert suppression.suppress(PHONE, "stop", "tool", now=NOW) is False
    assert len(entries("suppressed")) == len(entries("consent_revoked")) == 1


def test_unsuppress_needs_newer_consent(people, settings):
    consent.record(people[0].id, given(), now=NOW)
    suppression.suppress(PHONE, "stop", "tool", now=NOW)
    later = NOW + timedelta(days=2)
    consent.record(people[0].id, given(captured_at=NOW), now=later)  # not after the opt-out
    consent.record(people[0].id, given(captured_at=NOW + timedelta(days=1), ai_voice_disclosed=False), now=later)
    with pytest.raises(suppression.UnsuppressRefused):
        suppression.unsuppress(PHONE, "asked us back", settings.seller, now=later)
    rec = consent.record(people[0].id, given(captured_at=NOW + timedelta(days=1)), now=later)
    with pytest.raises(ValueError, match="reason"):
        suppression.unsuppress(PHONE, " ", settings.seller, now=later)
    suppression.unsuppress(PHONE, "asked us back", settings.seller, now=later)
    assert db.dnc_phones() == set()
    assert entries("unsuppressed") == [{"reason": "asked us back", "consent_id": rec.id}]
    assert evaluate_lead(people[0], settings, now=later, mode="phone").allowed
    suppression.suppress(PHONE, "stop again", "tool", now=later)
    assert len(entries("suppressed")) == 2 and audit.verify().ok


def test_consent_for_another_seller_or_from_before_the_opt_out_does_not_unblock(people, settings):
    lead = people[0]
    consent.record(lead.id, given(), now=NOW)
    suppression.suppress(PHONE, "stop", "tool", now=NOW)
    later = NOW + timedelta(days=2)
    consent.record(lead.id, given(seller="Other Co", captured_at=NOW + timedelta(days=1)), now=later)
    delayed = consent.record(lead.id, given(captured_at=NOW - timedelta(days=10)), now=later)
    assert "before the opt-out" in delayed.revoke_reason and delayed.revoked_at == later
    with pytest.raises(suppression.UnsuppressRefused):
        suppression.unsuppress(PHONE, "x", settings.seller, now=later)

    consent.record(lead.id, given(captured_at=NOW + timedelta(days=1)), now=later)
    suppression.unsuppress(PHONE, "asked us back", settings.seller, now=later)
    assert evaluate_lead(lead, settings, now=later, mode="phone").allowed
    consent.record(lead.id, given(captured_at=NOW - timedelta(days=10)), now=later)  # arrives after the block was lifted
    assert not consent_check(lead, settings, now=later).passed


# --------------------------------------------------------------------- seed
def test_seed_fixtures(database, settings):
    settings.demo_phone = "+14155550123"
    for _ in range(2):  # the second start adds nothing
        seed(settings)
    with db.session_scope() as s:
        leads = {lead.name: lead for lead in s.exec(select(db.Lead))}
        records = {r.phone: r for r in s.exec(select(ConsentRecord))}
        assert len(s.exec(select(ConsentRecord)).all()) == 4
    assert all(r.demo_fixture and "DEMO FIXTURE" in r.text for r in records.values())
    assert leads["Demo Homeowner"].phone == "+14155550123" in records
    assert leads["Kevin Brooks"].phone not in records
    assert db.dnc_phones() == {leads["James Carter"].phone}
    assert len(entries("suppressed")) == 1
    settings.dnc_registry_policy = "optional"  # the documented demo setup
    assert evaluate_lead(leads["Demo Homeowner"], settings, now=NOW, mode="phone").allowed


def test_seed_upgrades_an_existing_database(database, settings):
    with db.write_session() as s:  # as the previous version seeded it
        s.add(db.Lead(name="Demo Homeowner", phone="+15005550006", state="AZ"))
        s.add(db.Lead(name="James Carter", phone="+15125550199", state="TX"))
        s.add(db.Lead(name="Real Person", phone="+16025550188", state="AZ"))
        s.add(db.DncEntry(phone="+15125550199", reason="requested on a previous call"))
    settings.demo_phone = "+14155550123"
    seed(settings)
    with db.session_scope() as s:
        assert {r.phone for r in s.exec(select(ConsentRecord))} == {"+14155550123", "+15125550199"}
        assert len(s.exec(select(db.Lead)).all()) == 3
    assert len(entries("suppressed")) == 1


def test_seed_respects_an_opt_out_from_the_demo_phone(database, settings):
    settings.demo_phone = "+14155550123"
    seed(settings)
    suppression.suppress("+14155550123", "stop", "tool")
    seed(settings)
    with db.session_scope() as s:
        rec = s.exec(select(ConsentRecord).where(ConsentRecord.phone == "+14155550123")).one()
    assert rec.revoked_at is not None and "+14155550123" in db.dnc_phones()


# ---------------------------------------------------------------------- API
def test_consent_and_dnc_api(auth_client, frozen_clock):
    kevin = next(lead for lead in auth_client.get("/api/leads").json() if lead["name"] == "Kevin Brooks")
    url = f"/api/leads/{kevin['id']}/consent"
    assert auth_client.get(url).json()["satisfies_gate"] is False
    body = given(phone=kevin["phone"]).model_dump(mode="json")
    assert auth_client.post(url, json={k: v for k, v in body.items() if k != "text"}).status_code == 422
    assert auth_client.post(url, json={**body, "captured_at": "2027-01-01T00:00:00Z"}).status_code == 422
    assert auth_client.post(url, json=body).json()["satisfies_gate"] is True
    assert auth_client.post("/api/leads/999/consent", json=body).status_code == 404

    phone = {"phone": "(305) 555-0123", "reason": "asked by email"}
    assert auth_client.post("/api/dnc", json={**phone, "reason": " "}).status_code == 422
    assert auth_client.post("/api/dnc", json={**phone, "phone": "123"}).status_code == 422
    assert auth_client.post("/api/dnc", json=phone).json() == {"phone": kevin["phone"], "added": True}
    assert auth_client.post("/api/dnc", json=phone).json()["added"] is False
    assert auth_client.get(url).json()["problem"].startswith("consent was revoked")
    assert auth_client.post("/api/dnc/remove", json=phone).status_code == 409
    frozen_clock.advance(days=1)
    auth_client.post(url, json={**body, "captured_at": frozen_clock().isoformat()})
    assert auth_client.post("/api/dnc/remove", json=phone).json()["removed"] is True
    assert auth_client.post("/api/dnc/remove", json=phone).status_code == 404


def test_dashboard_opt_out_stops_a_ringing_call(auth_client, monkeypatch):
    stopped = []

    async def stop_ringing(phone):
        stopped.append((phone, phone in db.dnc_phones()))

    monkeypatch.setattr(auth_client.app.state.s.calls, "stop_ringing", stop_ringing)
    auth_client.post("/api/dnc", json={"phone": "(602) 555-0142", "reason": "asked by email"})
    assert stopped == [(PHONE, True)]
