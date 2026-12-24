import httpx
import pytest
import respx

from leadagent import keys
from leadagent.config import Settings

SID, TOKEN = "AC" + "0" * 32, "f" * 32
TWILIO = f"https://api.twilio.com/2010-04-01/Accounts/{SID}"


def settings(**kw):
    return Settings(_env_file=None, **kw)


def test_save_keeps_other_lines_and_is_private(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# note\nDEEPGRAM_API_KEY=      # old comment\nHOST=127.0.0.1\n")
    keys.save(env, {"DEEPGRAM_API_KEY": "new", "EMAIL_TO": "a@b.co"})
    assert env.read_text() == "# note\nDEEPGRAM_API_KEY=new\nHOST=127.0.0.1\nEMAIL_TO=a@b.co\n"
    assert env.stat().st_mode & 0o777 == 0o600


@respx.mock
def test_twilio_trial_is_reported_as_a_problem():
    respx.get(f"{TWILIO}.json").respond(json={"type": "Trial"})
    ok, detail = keys.check_twilio(settings(twilio_account_sid=SID, twilio_auth_token=TOKEN))
    assert not ok and "upgrade" in detail


@respx.mock
def test_twilio_number_must_be_on_the_account():
    respx.get(f"{TWILIO}.json").respond(json={"type": "Full"})
    route = respx.get(url__startswith=f"{TWILIO}/IncomingPhoneNumbers.json").respond(json={"incoming_phone_numbers": []})
    s = settings(twilio_account_sid=SID, twilio_auth_token=TOKEN, twilio_from_number="+14155550100")
    assert not keys.check_twilio(s)[0]
    route.respond(json={"incoming_phone_numbers": [{"sid": "PN1"}]})
    assert keys.check_twilio(s)[0]


@respx.mock
def test_anthropic_without_credit():
    respx.post("https://api.anthropic.com/v1/messages").respond(
        400, json={"error": {"message": "Your credit balance is too low"}})
    ok, detail = keys.check_anthropic(settings(anthropic_api_key="k"))
    assert not ok and "Billing" in detail


@respx.mock
@pytest.mark.parametrize("status, ok", [(400, True), (403, False), (404, False)])
def test_slack_check_posts_nothing(status, ok):
    route = respx.post("https://hooks.slack.com/services/x").respond(status)
    assert keys.check_slack(settings(slack_webhook_url="https://hooks.slack.com/services/x"))[0] is ok
    assert route.calls.last.request.content == b"{}"


@respx.mock
def test_calcom_lists_event_types_when_the_id_is_missing():
    respx.get("https://api.cal.com/v2/event-types").respond(json={"data": [{"id": 42, "title": "Site survey"}]})
    assert "42 = Site survey" in keys.check_calcom(settings(calcom_api_key="k"))[1]
    assert keys.check_calcom(settings(calcom_api_key="k", calcom_event_type_id=42))[0]


@respx.mock
def test_check_never_prints_a_key_and_fails_on_a_bad_one(tmp_path, capsys):
    respx.get("https://api.deepgram.com/v1/projects").respond(401)
    env = tmp_path / ".env"
    env.write_text("DEEPGRAM_API_KEY=super-secret-value-123456\n")
    assert keys.main(["--check"], env) == 1
    out = capsys.readouterr().out
    assert "PROBLEM  Deepgram" in out and "super-secret" not in out


@respx.mock
def test_interactive_run_saves_and_tests(tmp_path, monkeypatch, capsys):
    respx.get("https://api.deepgram.com/v1/projects").respond(json={})
    monkeypatch.setattr(keys, "SERVICES", [s for s in keys.SERVICES if s.name == "Deepgram"])
    monkeypatch.setattr("builtins.input", lambda _: "")
    answers = iter(["short", "d" * 40])
    monkeypatch.setattr(keys.getpass, "getpass", lambda _: next(answers))
    opened = []
    monkeypatch.setattr(keys.webbrowser, "open", opened.append)
    env = tmp_path / ".env"
    assert keys.main([], env) == 0
    assert "DEEPGRAM_API_KEY=" + "d" * 40 in env.read_text() and opened
    assert "d" * 40 not in capsys.readouterr().out


def test_unreachable_service_is_a_problem():
    def down(_):
        raise httpx.ConnectError("x")

    service = keys.Service("X", "", "", "", {}, down)
    assert not keys.test(service, settings())[0]
