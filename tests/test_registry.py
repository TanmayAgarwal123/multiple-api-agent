"""Loading registry files and the status of a number."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlmodel import select

from leadagent import audit, db, registry

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
LISTED, CLEAR = "+16025550100", "+16025550142"


@pytest.fixture
def load(database, tmp_path):
    def run(text: str, codes=("602",), downloaded_on: date = NOW.date()):
        path = tmp_path / "registry.txt"
        path.write_text(text)
        return registry.load_file(path, list(codes), downloaded_on, now=NOW)

    return run


def test_status_before_and_after_loading(load):
    assert registry.status(CLEAR, NOW) == "not_loaded"
    version = load("602,5550100\n6025550101\n\n602-555-0101\n")
    assert (version.numbers, version.active) == (2, True)
    assert registry.status(LISTED, NOW) == registry.status("+16025550101", NOW) == "listed"
    assert registry.status(CLEAR, NOW) == "clear"
    assert registry.status("+14805550142", NOW) == registry.status("+442079460958", NOW) == "not_covered"


def test_file_expires_after_31_days(load):
    load("6025550100\n", downloaded_on=NOW.date() - timedelta(days=31))
    assert registry.status(CLEAR, NOW) == "clear"
    assert registry.status(CLEAR, NOW + timedelta(days=1)) == "stale"
    assert registry.status(LISTED, NOW + timedelta(days=1)) == "listed"


@pytest.mark.parametrize(("text", "codes", "day", "message"), [
    ("6025550100\nnot a number\n", ["602"], NOW.date(), "line 2"),
    ("602555010\n", ["602"], NOW.date(), "line 1"),
    ("", ["602"], NOW.date(), "no numbers"),
    ("6025550100\n", ["602", "480"], NOW.date(), "480"),  # would otherwise report every 480 number as clear
    ("6025550100\n", [], NOW.date(), "area_codes"),
    ("6025550100\n", ["60"], NOW.date(), "area_codes"),
    ("6025550100\n", ["602"], NOW.date() + timedelta(days=1), "future"),
])
def test_bad_file_keeps_the_old_version(load, text, codes, day, message):
    old = load("6025550100\n")
    with pytest.raises(ValueError, match=message):
        load(text, codes, day)
    assert registry.active_version().id == old.id
    assert registry.status(LISTED, NOW) == "listed"
    with db.session_scope() as s:
        assert len(s.exec(select(registry.RegistryVersion)).all()) == 1
        assert {n.version_id for n in s.exec(select(registry.RegistryNumber))} == {old.id}


def test_new_version_replaces_the_old_one(load, monkeypatch):
    monkeypatch.setattr(registry, "BATCH", 2)  # several transactions per import
    load("6025550100\n")
    version = load("".join(f"602555020{n}\n" for n in range(5)))
    assert version.numbers == 5
    assert registry.status(LISTED, NOW) == "clear" and registry.status("+16025550204", NOW) == "listed"
    with db.session_scope() as s:
        assert {n.version_id for n in s.exec(select(registry.RegistryNumber))} == {version.id}
        entry = s.exec(select(audit.AuditEntry).order_by(audit.AuditEntry.seq.desc())).first()
    assert entry.kind == "registry_loaded"
    data = json.loads(entry.data)
    assert (data["numbers"], data["area_codes"], data["sha256"]) == (5, ["602"], version.sha256)


def test_old_version_answers_while_a_new_one_is_loading(load, monkeypatch):
    monkeypatch.setattr(registry, "BATCH", 1)
    load("6025550100\n")
    real, seen = registry._read_numbers, []

    def spy(path, digest):
        for number in real(path, digest):
            seen.append((registry.status(LISTED, NOW), registry.status("+16025550200", NOW)))
            yield number

    monkeypatch.setattr(registry, "_read_numbers", spy)
    load("6025550200\n6025550201\n")
    assert set(seen) == {("listed", "clear")}


def test_api(auth_client, settings, tmp_path):
    form = {"area_codes": "602, 480", "downloaded_on": "2026-12-01"}
    assert auth_client.get("/api/registry").json()["version"] is None
    assert auth_client.post("/api/registry", data=form).status_code == 422  # no file and no configured path
    files = {"file": ("r.txt", b"6025550100\n4805550100\n")}
    assert auth_client.post("/api/registry", data=form, files=files).json()["numbers"] == 2
    view = auth_client.get("/api/registry").json()
    assert (view["age_days"], view["stale"], view["policy"]) == (6, False, "required")
    bad = auth_client.post("/api/registry", data=form, files={"file": ("r.txt", b"hello\n")})
    assert bad.status_code == 422 and "line 1" in bad.json()["detail"]
    settings.dnc_registry_path = tmp_path / "configured.txt"
    settings.dnc_registry_path.write_text("6025550100\n")
    assert auth_client.post("/api/registry", data={**form, "area_codes": "602"}).json()["numbers"] == 1
