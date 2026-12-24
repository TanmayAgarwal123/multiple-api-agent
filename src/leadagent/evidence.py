"""One evidence file per call: what the system knew, decided and did."""

from __future__ import annotations

import hashlib
import html
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlmodel import col, func, select

from leadagent import audit, consent, db
from leadagent.audit import AuditEntry, AuditKind
from leadagent.consent import ConsentRecord

NOTICE = ("This is a record of what this system stored and did. It is not legal advice and does not state that a call "
          "was lawful. The hash chain shows edits and gaps, but someone with full access to the database could rebuild "
          "it. Store the head hash somewhere else to be able to detect that.")


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _recording(call: db.Call, finished: dict[str, Any] | None) -> dict[str, Any]:
    path = Path(call.recording_path) if call.recording_path else None
    now = _sha256(path) if path and path.is_file() else None
    at_end = (finished or {}).get("recording_sha256") or None
    return {"file": path.name if path else None, "sha256": now, "sha256_at_call_end": at_end,
            "unchanged": now == at_end if now and at_end else None}


def _against_log(stored: Any, logged: str | None) -> str:
    """Compare what the database holds now with the hash the audit log took when it was written."""
    if not logged:
        return "no hash on record"
    return "unchanged" if stored == logged else "CHANGED"


def build(call_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    """The evidence bundle, ready for JSON. Raises KeyError for an unknown call."""
    with db.session_scope() as s:
        call = s.get(db.Call, call_id)
        if call is None:
            raise KeyError(call_id)
        lead = s.get(db.Lead, call.lead_id)
        entries = s.exec(select(AuditEntry).where(AuditEntry.call_id == call_id).order_by(col(AuditEntry.seq))).all()
        until = call.dialed_at or call.created_at
        dials = s.exec(select(db.Call).where(
            db.Call.phone == call.phone, db.Call.mode == "phone", db.Call.id != call_id,
            col(db.Call.dialed_at) > until - timedelta(hours=24), col(db.Call.dialed_at) <= until,
        ).order_by(col(db.Call.dialed_at))).all()

        events = [{"seq": e.seq, "ts": e.ts, "kind": e.kind, "data": json.loads(e.data), "hash": e.hash}
                  for e in entries]

        def of(*kinds: AuditKind) -> list[dict[str, Any]]:
            return [{"seq": e["seq"], "ts": e["ts"], "kind": e["kind"], **e["data"]} for e in events if e["kind"] in kinds]

        decision = next(iter(of(AuditKind.GATE_DECISION)), None)
        if decision is None and call.compliance:
            decision = {"checks": call.compliance, "allowed": call.status != db.CallStatus.BLOCKED,
                        "note": "from the call row: the audit log has no gate decision for this call"}
        ref = next((c.get("ref", "") for c in (decision or {}).get("checks", []) if c["name"] == "consent"), "")
        record = s.get(ConsentRecord, int(ref.removeprefix("consent:"))) if ref else None
        logged = s.exec(select(AuditEntry.data).where(
            AuditEntry.kind == AuditKind.CONSENT_RECORDED.value,
            func.json_extract(AuditEntry.data, "$.consent_id") == record.id)).first() if record else None

    finished = next(reversed(of(AuditKind.CALL_FINISHED)), None)
    chain = audit.verify()
    consent_hash = json.loads(logged)["evidence_sha256"] if logged else None
    integrity = {
        "consent": _against_log(consent.evidence_hash(record), consent_hash) if record else "no consent record",
        "transcript": _against_log(audit.content_hash(call.transcript), (finished or {}).get("transcript_sha256")),
    }
    return {
        "notice": NOTICE,
        "generated_at": (now or db.utcnow()).isoformat(),
        "call": call.model_dump(mode="json", include={"id", "phone", "mode", "twilio_sid", "created_at", "dialed_at",
                                                      "started_at", "ended_at"}) | {"lead_name": lead.name if lead else ""},
        "consent": record.model_dump(mode="json") if record else None,
        "integrity": integrity,
        "gate_decision": decision,
        "dial_attempts_prior_24h": [{"call_id": c.id, "dialed_at": c.dialed_at.isoformat(), "outcome": c.outcome}
                                    for c in dials],
        "dial": of(AuditKind.DIAL_ATTEMPTED),
        "disclosure": of(AuditKind.DISCLOSURE_SPOKEN),
        "recording_events": of(AuditKind.RECORDING_STARTED, AuditKind.RECORDING_DECLINED),
        "transcript": call.transcript,
        "opt_out_events": of(AuditKind.OPT_OUT_DETECTED, AuditKind.SUPPRESSED, AuditKind.CONSENT_REVOKED),
        "outcome": {"status": call.status.value, "outcome": call.outcome, "disposition": call.disposition,
                    "block_reason": call.block_reason,
                    "events": of(AuditKind.TRANSFER_RESULT, AuditKind.VOICEMAIL_DETECTED)},
        "recording": _recording(call, finished),
        "audit": {"chain_ok": chain.ok, "entries": chain.entries, "first_bad_seq": chain.first_bad_seq,
                  "head_hash": chain.head, "call_entries": events},
    }


STYLE = """
body { font: 14px/1.5 system-ui, sans-serif; color: #111; max-width: 860px; margin: 32px auto; padding: 0 20px; }
h1 { font-size: 22px; margin: 0; } h2 { font-size: 15px; margin: 26px 0 6px; border-bottom: 1px solid #ccc; }
table { border-collapse: collapse; width: 100%; } td, th { text-align: left; vertical-align: top; padding: 4px 10px 4px 0;
border-bottom: 1px solid #eee; overflow-wrap: anywhere; } th { font-weight: 600; width: 190px; }
.notice { background: #f5f5f5; padding: 10px 12px; } .hash { font-family: ui-monospace, monospace; font-size: 12px; }
@media print { body { margin: 0; } h2 { break-after: avoid; } tr { break-inside: avoid; } }
"""


def _e(value: Any) -> str:
    if value is None or value == "" or value == []:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, dict | list):
        value = json.dumps(value, ensure_ascii=False)
    return html.escape(str(value))


def _pairs(values: dict[str, Any] | None, empty: str = "None on record.") -> str:
    if not values:
        return f"<p>{html.escape(empty)}</p>"
    rows = "".join(f"<tr><th>{_e(k.replace('_', ' '))}</th><td>{_e(v)}</td></tr>" for k, v in values.items())
    return f"<table>{rows}</table>"


def _table(rows: list[dict[str, Any]], columns: list[str], empty: str = "None on record.") -> str:
    if not rows:
        return f"<p>{html.escape(empty)}</p>"
    head = "".join(f"<th>{_e(c.replace('_', ' '))}</th>" for c in columns)
    body = "".join(f"<tr>{''.join(f'<td>{_e(r.get(c))}</td>' for c in columns)}</tr>" for r in rows)
    return f"<table><tr>{head}</tr>{body}</table>"


def render_html(bundle: dict[str, Any]) -> str:
    """Printable page with all text escaped."""
    decision, log = bundle["gate_decision"] or {}, bundle["audit"]
    if log["chain_ok"]:
        chain = f"Verified: {log['entries']} entries."
    else:
        chain = f"BROKEN at entry {log['first_bad_seq']} of {log['entries']}."
    checks = [{**c, "result": "passed" if c["passed"] else "failed" if c.get("enforced", True) else "failed (advisory)"}
              for c in decision.get("checks", [])]
    sections = [
        ("Call", _pairs(bundle["call"])),
        ("Outcome", _pairs(bundle["outcome"])),
        ("Consent relied on", _pairs(bundle["consent"], "No consent record was on file.")),
        ("Compared with the hashes in the audit log", _pairs(bundle["integrity"])),
        ("Gate decision", _pairs({k: v for k, v in decision.items() if k != "checks"})
         + _table(checks, ["name", "result", "detail", "rule_source"])),
        ("Dial", _table(bundle["dial"], ["ts", "mode", "dialed_at"], "No dial attempt was logged.")),
        ("Other dial attempts in the 24 hours before",
         _table(bundle["dial_attempts_prior_24h"], ["call_id", "dialed_at", "outcome"], "None.")),
        ("Disclosure", _table(bundle["disclosure"], ["ts", "text", "delivered", "attempt"], "No disclosure was logged.")),
        ("Recording", _pairs(bundle["recording"]) + _table(bundle["recording_events"], ["ts", "kind"], "")),
        ("Opt-out events", _table(bundle["opt_out_events"], ["ts", "kind", "source", "phrase", "reason"], "None.")),
        ("Transcript", _table(bundle["transcript"], ["ts", "role", "text"], "No conversation.")),
        ("Audit log", f"<p>{_e(chain)}</p>{_table(log['call_entries'], ['seq', 'ts', 'kind', 'hash'])}"),
    ]
    body = "".join(f"<h2>{_e(title)}</h2>{content}" for title, content in sections)
    title = f"Call evidence {bundle['call']['id']}"
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{_e(title)}</title>'
            f"<style>{STYLE}</style></head><body><h1>{_e(title)}</h1><p>Generated {_e(bundle['generated_at'])}</p>"
            f'<p class="notice">{_e(bundle["notice"])}</p>'
            f'<p>Audit chain head: <span class="hash">{_e(log["head_hash"])}</span></p>{body}</body></html>')
