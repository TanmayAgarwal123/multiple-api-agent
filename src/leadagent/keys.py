"""Set up the real keys: opens each provider's page, takes the key without showing it, tests it, saves it to .env.

    uv run python -m leadagent.keys           add what is missing, one service at a time
    uv run python -m leadagent.keys --check   only test what is there

Tests read account data and send nothing, except one one-word request to Claude (a fraction of a cent) that also
shows whether the account has credit. No key is ever printed.
"""

from __future__ import annotations

import argparse
import getpass
import re
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from leadagent import claude
from leadagent.config import Settings

Result = tuple[bool, str]


def _get(url: str, **kw) -> httpx.Response:
    return httpx.get(url, timeout=20, **kw)


def _verdict(r: httpx.Response, ok: str = "works") -> Result:
    if r.is_success:
        return True, ok
    if r.status_code in (401, 403):
        return False, f"the service refused this key (HTTP {r.status_code})"
    return False, f"unexpected answer (HTTP {r.status_code}); try again in a minute"


def check_anthropic(s: Settings) -> Result:
    r = httpx.post("https://api.anthropic.com/v1/messages", timeout=30,
                   headers={"x-api-key": s.anthropic_api_key, "anthropic-version": "2023-06-01"},
                   json={"model": s.anthropic_call_model, "max_tokens": 1,
                         "messages": [{"role": "user", "content": "Hi"}]})
    if r.status_code == 400 and "credit" in r.text.lower():
        return False, "the key is right, but the account has no credit; add some under Billing"
    if r.status_code == 404:
        return False, f"the key is right, but it cannot use the model {s.anthropic_call_model}"
    return _verdict(r, "works, and the account has credit")


def check_bedrock(s: Settings) -> Result:
    r = httpx.post(f"https://bedrock-mantle.{s.bedrock_region}.api.aws/anthropic/v1/messages", timeout=30,
                   headers={"Authorization": f"Bearer {s.aws_bearer_token_bedrock}", "anthropic-version": "2023-06-01"},
                   json={"model": claude.model_id(s, s.anthropic_call_model), "max_tokens": 1,
                         "messages": [{"role": "user", "content": "Hi"}]})
    if r.status_code == 401:
        return False, "Bedrock refused this key; it may have expired (short-term keys last 12 hours at most)"
    if r.status_code == 403:
        return False, (f"Bedrock refused the request in {s.bedrock_region}. Either the key belongs to another region, or it "
                       "lacks the permissions bedrock-mantle:CallWithBearerToken and bedrock-mantle:CreateInference, or "
                       "the account has no access to the model yet")
    if r.status_code == 404:
        return False, f"{s.anthropic_call_model} is not available to this account in {s.bedrock_region}"
    return _verdict(r, f"works in {s.bedrock_region}")


def check_deepgram(s: Settings) -> Result:
    return _verdict(_get("https://api.deepgram.com/v1/projects", headers={"Authorization": f"Token {s.deepgram_api_key}"}))


def check_cartesia(s: Settings) -> Result:
    return _verdict(_get("https://api.cartesia.ai/voices", params={"limit": 1}, headers={
        "Authorization": f"Bearer {s.cartesia_api_key}", "Cartesia-Version": "2026-08-14"}))


def check_twilio(s: Settings) -> Result:
    base = f"https://api.twilio.com/2010-04-01/Accounts/{s.twilio_account_sid}"
    auth = (s.twilio_account_sid, s.twilio_auth_token)
    r = _get(f"{base}.json", auth=auth)
    if not r.is_success:
        return _verdict(r)
    if r.json().get("type") == "Trial":
        return False, "the keys are right, but this is a trial account and trials block live audio; upgrade it"
    numbers = _get(f"{base}/IncomingPhoneNumbers.json", auth=auth, params={"PhoneNumber": s.twilio_from_number})
    if numbers.is_success and not numbers.json().get("incoming_phone_numbers"):
        return False, "the keys are right, but TWILIO_FROM_NUMBER is not a number on this account"
    return _verdict(numbers, "works, and the number is yours")


def check_resend(s: Settings) -> Result:
    r = _get("https://api.resend.com/domains", headers={"Authorization": f"Bearer {s.resend_api_key}"})
    if "restricted" in r.text and r.status_code in (401, 403):
        return True, "works (sending only)"
    return _verdict(r)


def check_slack(s: Settings) -> Result:
    # An empty message is refused as malformed by a working webhook, so nothing is posted.
    r = httpx.post(s.slack_webhook_url, json={}, timeout=20)
    if r.status_code == 400:
        return True, "works (nothing was posted)"
    return False, f"Slack does not know this address (HTTP {r.status_code})"


def check_hubspot(s: Settings) -> Result:
    return _verdict(_get("https://api.hubapi.com/crm/v3/objects/contacts", params={"limit": 1},
                         headers={"Authorization": f"Bearer {s.hubspot_token}"}), "works for reading contacts")


def check_calcom(s: Settings) -> Result:
    r = _get("https://api.cal.com/v2/event-types",
             headers={"Authorization": f"Bearer {s.calcom_api_key}", "cal-api-version": "2026-06-12"})
    if not r.is_success:
        return _verdict(r)
    data = r.json().get("data")
    events = {e["id"]: e.get("title", "") for e in data if "id" in e} if isinstance(data, list) else {}
    if s.calcom_event_type_id in events:
        return True, f"works, booking “{events[s.calcom_event_type_id]}”"
    listed = "; ".join(f"{i} = {title}" for i, title in events.items()) or "none yet, so create one"
    return False, f"the key is right; set CALCOM_EVENT_TYPE_ID to one of your event types: {listed}"


def check_ngrok(s: Settings) -> Result:
    if not s.public_base_url.startswith("https://"):
        return False, "PUBLIC_BASE_URL must be the https address ngrok shows"
    r = _get(f"{s.public_base_url}/healthz", headers={"ngrok-skip-browser-warning": "1"})
    if r.is_success:
        return True, "works, and reaches your running server"
    return False, "the address does not reach the server; start both ngrok and the server, then check again"


@dataclass
class Service:
    name: str
    needed_for: str
    url: str
    steps: str
    fields: dict[str, str]  # variable -> the shape a value must have
    check: Callable[[Settings], Result]
    public: set[str] = field(default_factory=set)  # not secret, so shown while typing


PHONE = r"\+[1-9]\d{7,14}"
SERVICES = [
    Service("Amazon Bedrock", "talking to Ava (Claude)", "https://console.aws.amazon.com/bedrock/home#/api-keys",
            "Create an API key in the region us-east-1, or set BEDROCK_REGION in .env to the region you use.\n"
            "  To use an Anthropic key instead, skip this one.",
            {"AWS_BEARER_TOKEN_BEDROCK": r"\S{40,}"}, check_bedrock),
    Service("Anthropic", "talking to Ava (Claude), without Bedrock", "https://platform.claude.com/keys/api-keys",
            "Create key, copy it. Then open Billing and add credit.", {"ANTHROPIC_API_KEY": r"sk-ant-\S+"},
            check_anthropic),
    Service("Deepgram", "talking to Ava", "https://console.deepgram.com",
            "Settings > API Keys > Create a New API Key.", {"DEEPGRAM_API_KEY": r"\S{20,}"}, check_deepgram),
    Service("Cartesia", "talking to Ava", "https://play.cartesia.ai/keys", "Create a key, copy it.",
            {"CARTESIA_API_KEY": r"sk_\S+"}, check_cartesia),
    Service("Twilio", "real phone calls", "https://1console.twilio.com/",
            "Upgrade the account (trials block live audio), buy a US number with Voice, then copy the Account SID and\n"
            "  Auth Token from the home page. Write phone numbers like +14155550100.",
            {"TWILIO_ACCOUNT_SID": r"AC[0-9a-fA-F]{32}", "TWILIO_AUTH_TOKEN": r"\S{32}", "TWILIO_FROM_NUMBER": PHONE,
             "DEMO_PHONE": PHONE}, check_twilio, {"TWILIO_ACCOUNT_SID", "TWILIO_FROM_NUMBER", "DEMO_PHONE"}),
    Service("ngrok", "real phone calls", "https://dashboard.ngrok.com/get-started/your-authtoken",
            "Install it, add your authtoken, run `ngrok http 8000`, and copy the https address it shows.",
            {"PUBLIC_BASE_URL": r"https://\S+"}, check_ngrok, {"PUBLIC_BASE_URL"}),
    Service("Resend", "the email with the recording", "https://resend.com/api-keys",
            "Create an API key. EMAIL_TO is the address you signed up with.",
            {"RESEND_API_KEY": r"re_\S+", "EMAIL_TO": r"[^@\s]+@[^@\s]+"}, check_resend, {"EMAIL_TO"}),
    Service("Slack", "the Slack post", "https://api.slack.com/apps?new_app=1",
            "Create an app, open Incoming Webhooks, switch it on, Add New Webhook, pick a channel, copy the address.",
            {"SLACK_WEBHOOK_URL": r"https://hooks\.slack\.com/services/\S+"}, check_slack),
    Service("HubSpot", "the CRM record", "https://app.hubspot.com",
            "Settings > Integrations > Service Keys > Create. Add the scopes crm.objects.contacts.read and\n"
            "  crm.objects.contacts.write.", {"HUBSPOT_TOKEN": r"\S{20,}"}, check_hubspot),
    Service("Cal.com", "real bookings", "https://app.cal.com/settings/developer/api-keys",
            "Create an event type first, then a key. If the check fails it lists your event types and their ids.",
            {"CALCOM_API_KEY": r"cal_\S+", "CALCOM_EVENT_TYPE_ID": r"[1-9]\d*"}, check_calcom,
            {"CALCOM_EVENT_TYPE_ID"}),
]


def save(env: Path, values: dict[str, str]) -> None:
    """Replace or add lines in .env, keep everything else, and make the file readable only by its owner."""
    lines = env.read_text().splitlines() if env.exists() else []
    for name, value in values.items():
        line = f"{name}={value}"
        at = next((i for i, old in enumerate(lines) if re.match(rf"{name}\s*=", old)), None)
        if at is None:
            lines.append(line)
        else:
            lines[at] = line
    env.touch(mode=0o600)
    env.chmod(0o600)
    env.write_text("\n".join(lines) + "\n")


def current(s: Settings, name: str) -> str:
    value = getattr(s, name.lower())
    if name == "PUBLIC_BASE_URL" and "localhost" in value:
        return ""
    return str(value or "")


def test(service: Service, s: Settings) -> Result:
    try:
        return service.check(s)
    except (httpx.HTTPError, ValueError) as e:
        return False, f"could not reach the service ({type(e).__name__})"


def ask(service: Service, name: str) -> str:
    read = input if name in service.public else getpass.getpass
    while value := read(f"  {name}: ").strip():
        if re.fullmatch(service.fields[name], value):
            return value
        print("  That does not look right. Try again, or press Enter to skip.")
    return ""


def main(argv: list[str] | None = None, env: Path = Path(".env")) -> int:
    parser = argparse.ArgumentParser(prog="leadagent.keys", description="Set up and test the real keys.")
    parser.add_argument("--check", action="store_true", help="only test the keys that are already there")
    only_check = parser.parse_args(argv).check
    example = env.with_name(".env.example")
    if not only_check and not env.exists():
        env.touch(mode=0o600)
        env.write_text(example.read_text() if example.exists() else "")
    failed = 0
    for service in SERVICES:
        s = Settings(_env_file=env)
        missing = [n for n in service.fields if not current(s, n)]
        if missing and service.name in ("Amazon Bedrock", "Anthropic") and s.claude_ready:
            continue  # one of the two is enough
        if missing and not only_check:
            print(f"\n{service.name}: needed for {service.needed_for}\n  {service.steps}\n  {service.url}")
            if input("  Press Enter to open the page, or type s to skip: ").strip().lower() == "s":
                continue
            webbrowser.open(service.url)
            print("  Secret keys stay hidden while you paste. Press Enter on an empty line to skip.")
            values = {n: v for n in missing if (v := ask(service, n))}
            save(env, values)
            s = Settings(_env_file=env)
            missing = [n for n in service.fields if not current(s, n)]
        if missing and not (service.name == "Cal.com" and missing == ["CALCOM_EVENT_TYPE_ID"]):
            print(f"  –  {service.name}: not set ({', '.join(missing)})")
            continue
        ok, detail = test(service, s)
        failed += not ok
        print(f"  {'OK' if ok else 'PROBLEM'}  {service.name}: {detail}")
    print("\nRestart the server to use new keys: uv run python -m leadagent.server")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
