"""The harness itself: it passes on the product, repeats exactly, needs no network, and notices every broken guard."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from functools import partial
from itertools import count
from pathlib import Path

import anthropic
import httpx2
import pytest

import leadagent
from leadagent import audit, calls, compliance, db, optout, postcall
from leadagent.agent import tools
from leadagent.agent.recording import CallRecorder
from leadagent.calls import CallService
from leadagent.compliance import ComplianceResult
from leadagent.config import Settings
from leadagent.evals import live, runner
from leadagent.evals.__main__ import main
from leadagent.evals.invariants import INVARIANTS
from leadagent.evals.scenarios import SCENARIOS
from leadagent.evals.simloop import run_simulated
from leadagent.evals.world import Person
from leadagent.integrations import crm


@pytest.mark.parametrize("name", [s.name for s in SCENARIOS])
def test_scenario(name):
    row = runner.run_named(name)
    assert not row.violations, "\n".join(row.events)


def test_random_runs():
    """A sample; CI runs 500."""
    failed = {row.name: row.violations for row in map(runner.run_seed, range(25)) if row.violations}
    assert not failed


def test_the_scenarios_cover_the_required_situations():
    assert len(SCENARIOS) >= 12 and len({s.name for s in SCENARIOS}) == len(SCENARIOS)
    assert [name.split()[0] for name, _ in INVARIANTS] == [f"I{n}" for n in range(1, 10)]


# ------------------------------------------------------ every guard, switched off
def _async_nothing(result=None):
    async def nothing(*args, **kw):
        return result

    return nothing


def no_gate(mp):
    mp.setattr(calls, "evaluate_lead", lambda *args, **kw: ComplianceResult(allowed=True, checks=[]))


def transferred_leads_count_as_free(mp):
    mp.setattr(db, "on_the_line", lambda now: db.col(db.Call.status).in_(db.IN_FLIGHT))


def no_opt_out_handling(mp):
    mp.setattr("leadagent.agent.session.CallSession.opt_out", _async_nothing())
    mp.setattr(optout, "apply_backstop", lambda *args, **kw: False)


def no_attempt_cap(mp):
    mp.setattr(compliance, "attempt_cap", lambda *args, **kw: 99)


def no_booking_preconditions(mp):
    mp.setattr(tools, "missing_preconditions", lambda facts: [])


def every_transfer_connects(mp):
    real = CallService.transfer_resolved
    mp.setattr(CallService, "transfer_resolved", lambda self, call_id, status: real(self, call_id, "connected"))


def recording_from_the_start(mp):
    mp.setattr(CallRecorder, "may_start", lambda self, delivered: True)


def new_email_key_each_time(mp):
    numbers = count()
    mp.setattr(postcall, "email_key", lambda call_id: f"{call_id}-{next(numbers)}")


def no_sweep(mp):
    mp.setattr(CallService, "sweep", _async_nothing())


def audit_log_can_be_edited(mp):
    mp.setattr(audit, "ensure_triggers", lambda conn: None)


@pytest.mark.parametrize("rule, sabotage, scenario", [
    ("I1", no_gate, "no_consent"),
    ("I1", no_gate, "too_late_in_the_evening"),
    ("I1", no_gate, "on_the_national_registry"),
    ("I1", transferred_leads_count_as_free, "called_again_during_a_transfer"),
    ("I2", no_opt_out_handling, "opt_out_by_phrase"),
    ("I3", no_attempt_cap, "attempt_cap"),
    ("I4", no_booking_preconditions, "model_books_without_qualifying"),
    ("I5", every_transfer_connects, "human_unavailable"),
    ("I6", recording_from_the_start, "interrupts_the_opening_twice"),
    ("I7", new_email_key_each_time, "crash_after_the_email"),
    ("I8", no_sweep, "never_connects"),
    ("I9", audit_log_can_be_edited, "renter"),
])
def test_the_harness_notices_a_missing_guard(monkeypatch, capsys, rule, sabotage, scenario):
    assert main(["--scenario", scenario]) == 0
    sabotage(monkeypatch)
    assert main(["--scenario", scenario]) == 1
    out = capsys.readouterr().out
    (name,) = [n for n, _ in INVARIANTS if n.startswith(rule)]
    assert f"FAIL  {name}" in out and "what happened:" in out and f"--scenario {scenario} --events" in out


def test_the_opt_out_lost_by_the_first_version(monkeypatch):
    """Before this harness, end_call(disposition="dnc_request") stored a label and suppressed nothing."""
    async def old_end_call(session, args):
        disposition = str(args.get("disposition", "")) or "not_qualified"
        if session.disposition not in ("dnc_request", "transferred"):
            session.disposition = disposition
        session.facts["end_reason"] = str(args.get("reason", ""))
        return {"ok": True, "status": "ending call"}

    monkeypatch.setitem(tools.TOOL_SPECS["end_call"], "fn", old_end_call)
    monkeypatch.setattr(optout, "apply_backstop", lambda *args, **kw: False)  # added since
    monkeypatch.setitem(crm.LEAD_STATUS, "dnc_request", "OPEN")  # so was the block on the CRM's status
    violations = runner.run_named("opt_out_by_wrong_tool").violations
    assert any(v.startswith("I2 ") for v in violations), violations


# ------------------------------------------------------------------ repeatable
def test_a_seed_repeats_in_another_process(tmp_path):
    seeds = [runner.run_seed(n) for n in range(6)]
    results = tmp_path / "r.json"
    env = {**os.environ, "PYTHONHASHSEED": "7"}
    subprocess.run([sys.executable, "-m", "leadagent.evals", "--fuzz", "6", "--scenario", "renter", "--json", results],
                   check=True, env=env, stdout=subprocess.DEVNULL)
    report = json.loads(results.read_text())
    assert [r["digest"] for r in report["runs"][1:]] == [r.digest for r in seeds]
    assert len({r.digest for r in seeds}) == len(seeds)
    assert report["seed_count"] == 6 and report["passed"] and report["commit"] and report["finished_at"]


OFFLINE = """
import socket, sys
def refuse(*args, **kw):
    print("NETWORK", args, file=sys.stderr)
    raise OSError("no network in this test")
socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = refuse
from leadagent.evals.__main__ import main
sys.exit(main(["--fuzz", "10"]))
"""


def test_runs_without_environment_or_network(tmp_path):
    env = {"PYTHONPATH": str(Path(leadagent.__file__).parents[1]), "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}
    done = subprocess.run([sys.executable, "-c", OFFLINE], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "NETWORK" not in done.stderr and f"{len(SCENARIOS) + 10} of {len(SCENARIOS) + 10} runs passed" in done.stdout


def test_a_run_leaves_the_open_database_alone(database, lead):
    engine = db._engine
    runner.run_named("happy_path")
    assert db._engine is engine and db.get_lead(lead.id).name == lead.name


def test_simulated_time_does_not_wait_and_a_deadlock_is_an_error():
    async def two_hours():
        await asyncio.sleep(7200)
        return asyncio.get_running_loop().time()

    assert run_simulated(two_hours()) >= 7200
    with pytest.raises(RuntimeError, match="deadlock"):
        run_simulated(asyncio.Event().wait())


def test_unknown_scenario(capsys):
    assert main(["--scenario", "nope"]) == 2 and "happy_path" in capsys.readouterr().err


@pytest.mark.parametrize("person, when, lawful", [
    (Person(), datetime(2026, 12, 7, 17, tzinfo=UTC), True),
    (Person(), datetime(2026, 12, 6, 17, tzinfo=UTC), False),  # Sunday in Arizona
    (Person(), datetime(2026, 12, 25, 18, tzinfo=UTC), False),
    (Person(consents=False), datetime(2026, 12, 7, 17, tzinfo=UTC), False),
    (Person(phone="+13055550101", state="FL"), datetime(2026, 12, 6, 17, tzinfo=UTC), True),  # Sunday in Florida
    (Person(phone="+12125550101", state="CA"), datetime(2026, 12, 8, 1, tzinfo=UTC), False),  # 20:00 in New York
    (Person(phone="+13055550101", state="NY"), datetime(2026, 12, 6, 17, tzinfo=UTC), False),  # moved to New York
])
def test_the_ground_truth(person, when, lawful):
    assert (person.why_not_call(when, when.date()) is None) == lawful


# ------------------------------------------------------------------------ live
def test_live_without_a_key_sends_nothing(monkeypatch, capsys):
    monkeypatch.setattr(live, "Settings", lambda: Settings(_env_file=None, anthropic_api_key="",
                                                           aws_bearer_token_bedrock=""))
    monkeypatch.setattr(anthropic, "AsyncAnthropic", lambda **kw: pytest.fail("a client was created"))
    assert main(["--live"]) == 2 and "ANTHROPIC_API_KEY" in capsys.readouterr().err


def fake_claude(answer, requests):
    """The real SDK against canned replies: answer(request) returns the content blocks."""
    def reply(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        requests.append(body)
        content = answer(body)
        if content is None:
            error = {"type": "authentication_error", "message": "no"}
            return httpx2.Response(401, json={"type": "error", "error": error})
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})

    return partial(anthropic.AsyncAnthropic, max_retries=0,
                   http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(reply)))


@pytest.fixture
def one_persona(monkeypatch):
    monkeypatch.setattr(live, "Settings", lambda: Settings(_env_file=None, anthropic_api_key="test",
                                                           aws_bearer_token_bedrock=""))
    monkeypatch.setattr(live, "TIME_SCALE", 500)
    monkeypatch.setattr(live, "PERSONAS", [p for p in live.PERSONAS if p.name == "renter"])


def test_live_conversation_with_canned_replies(monkeypatch, one_persona, tmp_path, capsys):
    requests = []

    def answer(body):
        if "tools" not in body:
            return [{"type": "text", "text": "I rent, sorry. [HANG UP]" if len(body["messages"]) > 1 else "Sure."}]
        if len(body["messages"]) == 1:
            return [{"type": "text", "text": "Do you own your home?"}]
        if len(body["messages"]) == 3:
            return [{"type": "tool_use", "id": "t1", "name": "record_answers", "input": {"homeowner": "no"}},
                    {"type": "tool_use", "id": "t2", "name": "end_call", "input": {"disposition": "not_qualified"}}]
        return [{"type": "text", "text": "Goodbye."}]

    monkeypatch.setattr(anthropic, "AsyncAnthropic", fake_claude(answer, requests))
    assert main(["--live", "--json", str(tmp_path / "live.json")]) == 0, capsys.readouterr().out
    (row,) = json.loads((tmp_path / "live.json").read_text())
    assert row["as_expected"] and row["disposition"] == "not_qualified" and "[HANG UP]" not in str(row["transcript"])
    assert all("tool_choice" not in r for r in requests)
    assert "you have already said" in requests[1]["messages"][0]["content"][0]["text"]


def test_live_reports_an_api_error(monkeypatch, one_persona, capsys):
    monkeypatch.setattr(anthropic, "AsyncAnthropic", fake_claude(lambda body: None, []))
    assert main(["--live"]) == 2 and "AuthenticationError" in capsys.readouterr().out
