"""Append-only, hash-chained audit log.

Each entry's hash covers its content and the previous entry's hash, so edits and gaps are detectable. Someone
with full database access could still rebuild the whole chain or cut off its end; store the head hash printed on
every export somewhere else to detect that.

    python -m leadagent.audit verify [--db PATH]    # exit code 1 on a broken chain
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from sqlalchemy import Connection
from sqlmodel import Field, Session, SQLModel, col, select

from leadagent import db

GENESIS = "0" * 64


class AuditKind(StrEnum):
    """Entry kinds. The comment gives the writer and the `data` keys the evidence export can rely on."""

    CONSENT_RECORDED = "consent_recorded"  # consent.record: consent_id, lead_id, seller, evidence_sha256
    CONSENT_REVOKED = "consent_revoked"  # suppression, consent.record: consent_id, reason
    SUPPRESSED = "suppressed"  # suppression: reason, source, consents_revoked, items_cancelled
    UNSUPPRESSED = "unsuppressed"  # suppression: reason, consent_id
    REGISTRY_LOADED = "registry_loaded"  # registry: version_id, sha256, area_codes, downloaded_on, numbers
    GATE_DECISION = "gate_decision"  # CallService.start: allowed, mode, reason, policy_version, checks
    DIAL_ATTEMPTED = "dial_attempted"  # CallService.start: mode, dialed_at
    DISCLOSURE_SPOKEN = "disclosure_spoken"  # bot: text, delivered, attempt
    RECORDING_STARTED = "recording_started"  # bot: (none)
    RECORDING_DECLINED = "recording_declined"  # tools: (none)
    OPT_OUT_DETECTED = "opt_out_detected"  # CallSession.opt_out, optout.apply_backstop: source, phrase
    TRANSFER_RESULT = "transfer_result"  # CallService.transfer_resolved: status
    VOICEMAIL_DETECTED = "voicemail_detected"  # CallService.mark_voicemail: policy, message_left
    CALL_FINISHED = "call_finished"  # CallService: status, outcome, disposition, recording_sha256, transcript_sha256


class AuditEntry(SQLModel, table=True):
    __tablename__ = "audit_log"

    seq: int | None = Field(default=None, primary_key=True)
    ts: str  # UTC ISO 8601, stored as the exact text that was hashed
    kind: str = Field(index=True)
    call_id: str | None = Field(default=None, index=True)
    phone: str = Field(default="", index=True)
    data: str = "{}"  # canonical JSON, stored as the exact text that was hashed
    prev_hash: str
    hash: str


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    entries: int
    first_bad_seq: int | None
    head: str


def canonical_json(value: Any) -> str:
    def encode(v: Any) -> str:
        return v.isoformat() if isinstance(v, date | datetime) else str(v)

    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=encode)


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _hash(prev_hash: str, seq: int, ts: str, kind: str, call_id: str | None, phone: str, data: str) -> str:
    return hashlib.sha256((prev_hash + canonical_json([seq, ts, kind, call_id, phone, data])).encode()).hexdigest()


def append(
    kind: str,
    *,
    phone: str = "",
    call_id: str | None = None,
    data: dict[str, Any],
    now: datetime | None = None,
    session: Session | None = None,
) -> int:
    """Append one entry and return its seq.

    Without `session` it commits in its own db.write_session(). With one, the entry joins the
    caller's transaction, which must have come from db.write_session().
    """
    if session is None:
        with db.write_session() as s:
            return append(kind, phone=phone, call_id=call_id, data=data, now=now, session=s)
    last = session.exec(select(AuditEntry).order_by(col(AuditEntry.seq).desc()).limit(1)).first()
    seq, prev = ((last.seq or 0) + 1, last.hash) if last else (1, GENESIS)
    content = (seq, (now or db.utcnow()).isoformat(), str(kind), call_id, phone, canonical_json(data))
    _, ts, kind, _, _, text = content
    session.add(AuditEntry(seq=seq, ts=ts, kind=kind, call_id=call_id, phone=phone, data=text, prev_hash=prev,
                           hash=_hash(prev, *content)))
    session.flush()
    return seq


Row = tuple[int, str, str, str | None, str, str, str, str]
COLUMNS = "seq, ts, kind, call_id, phone, data, prev_hash, hash"


def verify_rows(rows: Iterable[Row]) -> VerifyResult:
    """Rows in seq order. After the first broken entry the rest is only counted."""
    count, bad, head = 0, None, GENESIS
    for seq, ts, kind, call_id, phone, data, prev_hash, stored in rows:
        count += 1
        if bad is not None:
            continue
        if seq != count:
            bad = count  # the entry that is missing
        elif prev_hash != head or stored != _hash(prev_hash, seq, ts, kind, call_id, phone, data):
            bad = seq
        else:
            head = stored
    return VerifyResult(ok=bad is None, entries=count, first_bad_seq=bad, head=head)


def verify() -> VerifyResult:
    """Recompute the whole chain. `head` is the hash of the last good entry."""
    with db.session_scope() as s:
        rows = s.connection().exec_driver_sql(f"SELECT {COLUMNS} FROM audit_log ORDER BY seq")
        return verify_rows(tuple(row) for row in rows)


def ensure_triggers(conn: Connection) -> None:
    """Idempotently create the triggers that reject changes to existing entries. Called by every init_db."""
    for name, event in (
        ("audit_no_update", "UPDATE ON audit_log"),
        ("audit_no_delete", "DELETE ON audit_log"),
        # INSERT OR REPLACE would otherwise overwrite an entry without firing the other two.
        ("audit_no_replace", "INSERT ON audit_log WHEN EXISTS (SELECT 1 FROM audit_log WHERE seq = NEW.seq)"),
    ):
        conn.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS {name} BEFORE {event} "
                             "BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m leadagent.audit")
    parser.add_argument("command", choices=["verify"])
    parser.add_argument("--db", type=Path, help="database file (default: the configured one)")
    path = parser.parse_args(argv).db
    if path is None:
        from leadagent.config import get_settings

        path = get_settings().db_path
    # Plain read-only sqlite3: checking must not upgrade the database or restore dropped triggers.
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            result = verify_rows(conn.execute(f"SELECT {COLUMNS} FROM audit_log ORDER BY seq"))
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"cannot read the audit log in {path}: {e}", file=sys.stderr)
        return 2
    if result.ok:
        print(f"OK: {result.entries} entries, head {result.head}")
        return 0
    print(f"BROKEN at entry {result.first_bad_seq} of {result.entries}; last good hash {result.head}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
