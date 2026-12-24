"""The evidence export and the ops page."""

import hashlib
import json
import re
import shutil
import subprocess
import time
from datetime import timedelta, timezone
from html.parser import HTMLParser

import pytest

from leadagent import audit, consent, db, evidence, server
from leadagent.consent import ConsentInput

SCRIPT = "<script>alert(1)</script>"


def finished(client, lead_id: int = 2) -> str:
    call_id = client.post("/api/calls", json={"lead_id": lead_id, "mode": "simulated"}).json()["call_id"]
    deadline = time.monotonic() + 10
    while client.get(f"/api/calls/{call_id}").json()["status"] in ("dialing", "in_progress", "processing"):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return call_id


def test_evidence_of_a_dry_run(auth_client, settings, frozen_clock):
    settings.dry_run_pace_seconds = 0
    with db.write_session() as s:  # Maria was dialed an hour ago, and two days ago
        for call_id, hours in (("recent", 1), ("old", 48)):
            s.add(db.Call(id=call_id, lead_id=2, phone="+16025550142", status=db.CallStatus.NO_ANSWER, outcome="no_answer",
                          dialed_at=frozen_clock() - timedelta(hours=hours)))
    call_id = finished(auth_client)
    audit.append("opt_out_detected", call_id=call_id, data={"source": "transcript", "phrase": "stop calling"})
    reply = auth_client.get(f"/api/calls/{call_id}/evidence")
    assert "attachment" in reply.headers["content-disposition"]
    e = reply.json()
    assert e["call"]["id"] == call_id and e["call"]["lead_name"] == "Maria Lopez"
    assert e["consent"]["phone"] == "+16025550142" and e["consent"]["demo_fixture"] is True
    assert e["gate_decision"]["allowed"] is True and len(e["gate_decision"]["checks"]) == 9
    assert len(e["gate_decision"]["policy_version"]) == 16 and "note" not in e["gate_decision"]
    assert [d["call_id"] for d in e["dial_attempts_prior_24h"]] == ["recent"]
    assert "an AI assistant" in e["disclosure"][0]["text"] and e["disclosure"][0]["ts"]
    assert len(e["transcript"]) >= 10
    assert e["opt_out_events"][0]["phrase"] == "stop calling"
    assert (e["outcome"]["status"], e["outcome"]["outcome"]) == ("completed", "answered")
    assert e["recording"] == {"file": None, "sha256": None, "sha256_at_call_end": None, "unchanged": None}
    assert e["audit"]["chain_ok"] is True and e["audit"]["head_hash"] == audit.verify().head
    assert "not legal advice" in e["notice"]
    page = auth_client.get(f"/api/calls/{call_id}/evidence?format=html").text
    for text in (e["audit"]["head_hash"], "not legal advice", "an AI assistant", "stop calling", "Verified:", "recent"):
        assert text in page
    assert auth_client.get("/api/calls/nope/evidence").status_code == 404
    assert auth_client.get(f"/api/calls/{call_id}/evidence?format=pdf").status_code == 422
    assert auth_client.get(f"/api/calls/{call_id}/evidence", headers={"Authorization": ""}).status_code == 401


def test_recording_hash_matches_the_file(lead, tmp_path):
    wav = tmp_path / "call1.wav"
    wav.write_bytes(b"RIFF audio")
    digest = hashlib.sha256(b"RIFF audio").hexdigest()
    db.update_call("call1", recording_path=str(wav), status=db.CallStatus.COMPLETED)
    audit.append("call_finished", call_id="call1", data={"recording_sha256": digest})
    rec = evidence.build("call1")["recording"]
    assert rec == {"file": "call1.wav", "sha256": digest, "sha256_at_call_end": digest, "unchanged": True}
    wav.write_bytes(b"RIFF edited")
    assert evidence.build("call1")["recording"]["unchanged"] is False


def test_evidence_shows_the_consent_the_gate_relied_on(auth_client, settings, frozen_clock):
    settings.dry_run_pace_seconds = 0
    call_id = finished(auth_client)
    used = evidence.build(call_id)["consent"]["id"]
    consent.record(2, ConsentInput(phone="+16025550142", seller=settings.seller, text="a later form", source_url="https://x",
                                   captured_at=frozen_clock(), ai_voice_disclosed=True, not_condition_of_purchase=True),
                   now=frozen_clock())
    assert evidence.build(call_id)["consent"]["id"] == used


def test_blocked_call_has_evidence_without_consent(auth_client):
    r = auth_client.post("/api/calls", json={"lead_id": 4, "mode": "phone"}).json()  # Kevin
    e = auth_client.get(f"/api/calls/{r['call_id']}/evidence").json()
    assert e["consent"] is None and e["gate_decision"]["allowed"] is False
    assert e["outcome"]["status"] == "blocked" and e["dial"] == []
    page = auth_client.get(f"/api/calls/{r['call_id']}/evidence?format=html").text
    assert "No consent record was on file" in page
    listed = auth_client.get("/api/decisions").json()[0]
    assert (listed["call_id"], listed["lead_name"], listed["allowed"]) == (r["call_id"], "Kevin Brooks", False)
    assert "no written consent" in listed["reason"]


def test_broken_chain_is_stated_on_the_export(lead, settings):
    audit.append("call_finished", call_id="call1", data={})
    with db.write_session() as s:
        s.connection().exec_driver_sql("DROP TRIGGER audit_no_update")
        s.connection().exec_driver_sql("UPDATE audit_log SET data = '{\"x\":1}'")
    bundle = evidence.build("call1")
    assert bundle["audit"]["chain_ok"] is False and "BROKEN at entry 1" in evidence.render_html(bundle)


def test_edited_consent_or_transcript_is_reported(auth_client, settings):
    settings.dry_run_pace_seconds = 0
    call_id = finished(auth_client)
    clean = evidence.build(call_id)
    assert clean["integrity"] == {"consent": "unchanged", "transcript": "unchanged"}
    with db.write_session() as s:
        s.connection().exec_driver_sql("UPDATE consentrecord SET text = 'FORGED', ip = '9.9.9.9' WHERE id = ?",
                                       (clean["consent"]["id"],))
        s.connection().exec_driver_sql("UPDATE call SET transcript = replace(transcript, 'Sure', 'Never') WHERE id = ?",
                                       (call_id,))
    bundle = evidence.build(call_id)
    assert bundle["audit"]["chain_ok"] is True  # the log itself was not touched
    assert bundle["integrity"] == {"consent": "CHANGED", "transcript": "CHANGED"}
    assert evidence.render_html(bundle).count("CHANGED") == 2


def test_consent_captured_in_another_timezone_still_matches(auth_client, settings, frozen_clock):
    settings.dry_run_pace_seconds = 0
    captured = (frozen_clock() - timedelta(hours=1)).astimezone(timezone(timedelta(hours=-7)))
    consent.record(2, ConsentInput(phone="+16025550142", seller=settings.seller, text="a form", source_url="https://x",
                                   captured_at=captured, ai_voice_disclosed=True, not_condition_of_purchase=True),
                   now=frozen_clock())
    assert evidence.build(finished(auth_client))["integrity"]["consent"] == "unchanged"


def test_a_call_from_before_the_hashes_says_so(lead):
    assert evidence.build("call1")["integrity"] == {"consent": "no consent record", "transcript": "no hash on record"}


def test_dry_run_does_not_claim_to_record(auth_client, settings):
    settings.dry_run_pace_seconds = 0
    (spoken,) = evidence.build(finished(auth_client))["disclosure"]
    assert "is recorded" not in spoken["text"] and "not recorded" in spoken["text"] and spoken["simulated"] is True


class Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.seen: set[str] = set()

    def handle_starttag(self, tag, attrs) -> None:
        self.seen.add(tag)


def test_html_export_escapes_everything(lead):
    with db.write_session() as s:
        s.get_one(db.Lead, lead.id).name = SCRIPT
    db.update_call("call1", transcript=[{"role": "lead", "text": f"{SCRIPT}<img src=x>", "ts": "<b>"}], disposition=SCRIPT,
                   block_reason=SCRIPT)
    for kind in ("disclosure_spoken", "opt_out_detected"):
        audit.append(kind, call_id="call1", data={"text": SCRIPT, "phrase": SCRIPT, "reason": SCRIPT, "source": SCRIPT})
    page = evidence.render_html(evidence.build("call1"))
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    tags = Tags()
    tags.feed(page)
    assert not tags.seen & {"script", "img", "b"}


def test_ops_page_escapes_everything(auth_client):
    page, source = auth_client.get("/static/ops.html"), auth_client.get("/static/ops.js").text
    assert page.status_code == 200 and "/static/styles.css" in page.text
    # The only way markup gets into the page is show(), which escapes anything html`` did not build.
    assert re.findall(r"\S*(?:innerHTML|outerHTML|insertAdjacentHTML|document\.write)", source) == ["$(sel).innerHTML"]
    assert source.count("new Safe(") == 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_ops_page_renders_a_hostile_lead_name_as_text():
    pure = (server.STATIC / "ops.js").read_text().split("// ------------------------------------------------------------------ page")[0]
    check = {"name": "consent", "passed": False, "detail": f'"{SCRIPT}'}
    data = {"name": SCRIPT, "lead_name": SCRIPT, "phone": SCRIPT, "reason": SCRIPT, "call_id": '"><img src=x>', "status": SCRIPT,
            "mode": SCRIPT, "checks": [check], "compliance": [check], "items_by_state": {SCRIPT: 1}, "last_call_id": "x"}
    names = ("campaignRows", "itemRows", "decisionRows", "consentRows", "dncRows")
    script = f"{pure}\nconst d = {json.dumps([data])};\nconsole.log([{', '.join(names)}].map((f) => f(d).text).join('\\n'));"
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=20, check=True).stdout
    assert out.count("&lt;script&gt;alert(1)&lt;/script&gt;") >= 10
    tags = Tags()
    tags.feed(out)
    assert not tags.seen & {"script", "img"}
