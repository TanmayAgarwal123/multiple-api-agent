"""The hash chain, its triggers and the CLI."""

import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy.exc import DatabaseError
from sqlmodel import select

from leadagent import audit, db


@pytest.fixture
def log(database):
    for n in range(5):
        audit.append("suppressed", phone="+16025550142", call_id="c1", data={"n": n, "text": "Zoë <b>"})


def raw_edit(settings, *statements: str) -> None:
    """As someone with the database file would do it: drop the triggers first."""
    conn = sqlite3.connect(settings.db_path)
    for name in ("audit_no_update", "audit_no_delete", "audit_no_replace"):
        conn.execute(f"DROP TRIGGER {name}")
    for statement in statements:
        conn.execute(statement)
    conn.commit()
    conn.close()


def test_chain_verifies_and_links(log):
    result = audit.verify()
    with db.session_scope() as s:
        rows = s.exec(select(audit.AuditEntry).order_by(audit.AuditEntry.seq)).all()
    assert (result.ok, result.entries, result.first_bad_seq, result.head) == (True, 5, None, rows[-1].hash)
    assert [r.prev_hash for r in rows] == [audit.GENESIS, *(r.hash for r in rows[:-1])]
    assert audit.append("suppressed", data={}) == 6


def test_empty_log_is_valid(database):
    assert audit.verify() == audit.VerifyResult(True, 0, None, audit.GENESIS)


@pytest.mark.parametrize("statement", [
    "UPDATE audit_log SET data = '{}' WHERE seq = 2",
    "DELETE FROM audit_log WHERE seq = 5",
    "INSERT OR REPLACE INTO audit_log SELECT seq, ts, kind, call_id, phone, '{}', prev_hash, hash FROM audit_log",
])
def test_existing_entries_cannot_be_changed(log, statement):
    with pytest.raises(DatabaseError, match="append-only"), db.write_session() as s:
        s.connection().exec_driver_sql(statement)
    assert audit.verify().ok and audit.verify().entries == 5


@pytest.mark.parametrize(("statement", "bad"), [
    ("UPDATE audit_log SET data = replace(data, '3', '9') WHERE seq = 4", 4),
    ("UPDATE audit_log SET phone = '+1' WHERE seq = 1", 1),
    ("UPDATE audit_log SET ts = '2020-01-01' WHERE seq = 5", 5),
    ("UPDATE audit_log SET call_id = NULL WHERE seq = 2", 2),
    ("DELETE FROM audit_log WHERE seq = 3", 3),
])
def test_tampering_is_located(log, settings, statement, bad, capsys):
    path = ["verify", "--db", str(settings.db_path)]
    assert audit.main(path) == 0 and audit.verify().head in capsys.readouterr().out
    raw_edit(settings, statement)
    result = audit.verify()
    assert (result.ok, result.first_bad_seq) == (False, bad)
    assert audit.main(path) == 1 and f"entry {bad} " in capsys.readouterr().out


def test_cli_as_a_module(log, settings, tmp_path):
    def run(path) -> int:
        command = [sys.executable, "-m", "leadagent.audit", "verify", "--db", str(path)]
        return subprocess.run(command, capture_output=True, timeout=30).returncode

    assert run(settings.db_path) == 0
    raw_edit(settings, "UPDATE audit_log SET data = '{}' WHERE seq = 2")
    assert run(settings.db_path) == 1
    assert run(tmp_path / "missing.db") == 2 and not (tmp_path / "missing.db").exists()


def test_entry_joins_the_callers_transaction(log):
    with pytest.raises(RuntimeError), db.write_session() as s:
        audit.append("suppressed", data={}, session=s)
        raise RuntimeError
    assert audit.verify().entries == 5


def test_200_concurrent_appends_keep_one_chain(database):
    with ThreadPoolExecutor(16) as pool:
        seqs = list(pool.map(lambda n: audit.append("suppressed", data={"n": n}), range(200)))
    assert sorted(seqs) == list(range(1, 201))
    assert audit.verify().ok and audit.verify().entries == 200


def test_verify_api(auth_client):
    body = auth_client.get("/api/audit/verify").json()
    assert body["ok"] is True and body["entries"] > 0 and len(body["head"]) == 64
