"""Schema upgrades, the in-flight index and the write lock."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from leadagent import db
from leadagent.config import Settings

# The schema as created before phone, outcome, dialed_at and campaign_item_id existed.
LEGACY = """
CREATE TABLE lead (id INTEGER NOT NULL PRIMARY KEY, name VARCHAR NOT NULL, phone VARCHAR NOT NULL,
  email VARCHAR NOT NULL, address VARCHAR NOT NULL, state VARCHAR NOT NULL, timezone VARCHAR NOT NULL,
  consent BOOLEAN NOT NULL, source VARCHAR NOT NULL, notes VARCHAR NOT NULL, created_at DATETIME NOT NULL);
CREATE TABLE call (id VARCHAR NOT NULL PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES lead (id),
  mode VARCHAR NOT NULL, status VARCHAR(11) NOT NULL, block_reason VARCHAR NOT NULL, compliance JSON,
  twilio_sid VARCHAR NOT NULL, created_at DATETIME NOT NULL, started_at DATETIME, ended_at DATETIME,
  disposition VARCHAR NOT NULL, recording_path VARCHAR NOT NULL, transcript JSON, facts JSON, summary JSON,
  delivery JSON);
INSERT INTO lead VALUES (1, 'Maria', '+16025550142', '', '', 'AZ', '', 1, 'web form', '', '2026-12-01 10:00:00.000000');
"""


def legacy_call(call_id: str, status: str, sid: str = "") -> str:
    return (f"INSERT INTO call VALUES ('{call_id}', 1, 'phone', '{status}', '', '[]', '{sid}', "
            "'2026-12-01 10:00:00.000000', NULL, NULL, '', '', '[]', '{}', '{}', '{}');")


def add_call(**kw) -> None:
    with db.session_scope() as s:
        s.add(db.Call(**{"lead_id": 1, "phone": "+16025550142", **kw}))
        s.commit()


def test_legacy_database_upgrades_with_stuck_calls(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as raw:
        raw.executescript(LEGACY + legacy_call("stuck1", "IN_PROGRESS", "CA1") + legacy_call("stuck2", "DIALING")
                          + legacy_call("done", "COMPLETED"))
    raw.close()
    for _ in range(2):  # the second run must change nothing
        db.init_db(path)
        for call_id in ("stuck1", "stuck2"):
            call = db.get_call(call_id)
            assert (call.status, call.outcome) == (db.CallStatus.PROCESSING, db.CallOutcome.INTERRUPTED)
        done = db.get_call("done")
        assert (done.status, done.outcome, done.phone) == (db.CallStatus.COMPLETED, "", "+16025550142")
        assert db.get_call("stuck1").dialed_at == db.get_call("stuck1").created_at  # it reached Twilio
        assert done.dialed_at is None
        assert db.get_lead(1).timezone_verified is False
    add_call(id="new")
    with pytest.raises(IntegrityError):
        add_call(id="new2")


@pytest.mark.parametrize("status", ["DIALING", "IN_PROGRESS"])
def test_index_rejects_second_in_flight_row(settings, lead, status):
    """Raw SQL, so this fails if the index predicate stops matching the stored values."""
    with sqlite3.connect(settings.db_path) as raw, pytest.raises(sqlite3.IntegrityError):
        raw.execute("INSERT INTO call (id, lead_id, phone, mode, status, outcome, block_reason, twilio_sid, created_at,"
                    f" disposition, recording_path) VALUES ('x', 1, '{lead.phone}', 'phone', '{status}', '', '', '',"
                    " '2026-12-01', '', '')")
    raw.close()


def test_in_flight_follows_status(lead):
    assert db.in_flight(lead.phone) and not db.in_flight("+16025550199")
    db.update_call("call1", status=db.CallStatus.COMPLETED)
    assert not db.in_flight(lead.phone)


def test_interrupt_in_flight_frees_the_number(lead):
    assert db.interrupt_in_flight() == 1
    assert db.get_call("call1").outcome == "interrupted" and not db.in_flight(lead.phone)
    assert db.interrupt_in_flight() == 0


def test_attempts_count_dialed_phone_calls_only(lead, frozen_clock):
    now, done = frozen_clock(), db.CallStatus.COMPLETED
    add_call(id="a", status=done, dialed_at=now - timedelta(hours=23, minutes=59))
    add_call(id="b", lead_id=2, status=done, dialed_at=now)  # another lead, same number
    add_call(id="c", status=done, dialed_at=now - timedelta(hours=24))  # exactly at the edge: expired
    add_call(id="d", status=done)  # never dialed
    add_call(id="e", status=done, mode="browser", dialed_at=now)
    add_call(id="f", status=done, phone="+16025550199", dialed_at=now)
    assert db.attempts_since(lead.phone, now - timedelta(hours=24)) == 2


def test_write_session_serialises_read_then_write(database):
    with db.write_session() as s:
        s.add(db.DncEntry(phone="+1", reason="0"))

    def bump(_: int) -> None:
        with db.write_session() as s:
            entry = s.get(db.DncEntry, "+1")
            entry.reason = str(int(entry.reason) + 1)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(bump, range(50)))
    with db.session_scope() as s:
        assert s.get(db.DncEntry, "+1").reason == "50"


def test_write_session_rolls_back_on_error(database):
    with pytest.raises(RuntimeError), db.write_session() as s:
        s.add(db.DncEntry(phone="+1"))
        s.flush()
        raise RuntimeError
    assert db.dnc_phones() == set()


def test_env_example_parses_as_the_demo_setup(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    s = Settings(_env_file=".env.example")
    assert (s.api_token, s.dnc_registry_policy, s.seller) == ("", "optional", "SunPeak Solar")
    assert Settings(_env_file=None).dnc_registry_policy == "required"
