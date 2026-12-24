import asyncio

import httpx

from leadagent import db
from leadagent.events import EventBus
from leadagent.integrations import Integrations, base, notify
from leadagent.postcall import process_call
from leadagent.server import create_app

TRANSCRIPT = [
    {"role": "agent", "text": "Hi Maria, this is Ava, an AI assistant from SunPeak Solar."},
    {"role": "lead", "text": "Hi, yes I own the house, bill is about 220 a month."},
]


def prepare(tmp_path, **kw):
    wav = tmp_path / "recordings" / "call1.wav"
    wav.parent.mkdir(parents=True, exist_ok=True)
    wav.write_bytes(b"RIFF....fake")
    fields = dict(
        transcript=TRANSCRIPT, disposition="qualified", recording_path=str(wav),
        facts={"monthly_bill_usd": 220, "appointment": {"id": "mock-1", "spoken": "Tuesday at 10:00 AM"},
               "solar_estimate": {"system_kw": 6.2, "annual_savings_usd": 2640}},
    )
    fields.update(kw)
    db.update_call("call1", **fields)


async def test_full_delivery_with_mocks(settings, lead, tmp_path):
    prepare(tmp_path)
    integ = Integrations.from_settings(settings)
    delivery = await process_call("call1", settings, integ, EventBus())
    assert {k: v["status"] for k, v in delivery.items()} == {
        "summary": "ok", "crm": "ok", "email": "ok", "slack": "ok"}
    call = db.get_call("call1")
    assert call.status == db.CallStatus.COMPLETED
    assert call.summary["score"] >= 80 and call.summary["qualified"]
    outbox = list(settings.outbox_dir.iterdir())
    email = next(p for p in outbox if p.suffix == ".html").read_text()
    assert "call1.wav" in email and "Maria Lopez" in email and "Tuesday at 10:00 AM" in email
    assert any(p.suffix == ".json" for p in outbox)


async def test_failed_step_is_isolated_and_retry_only_reruns_failures(settings, lead, tmp_path):
    prepare(tmp_path)
    integ = Integrations.from_settings(settings)
    calls = {"email": 0}
    real_send = integ.email.send

    async def flaky_slack(text, blocks):
        raise RuntimeError("slack 500")

    async def counting_email(**kw):
        calls["email"] += 1
        return await real_send(**kw)

    integ.slack.send = flaky_slack
    integ.email.send = counting_email
    delivery = await process_call("call1", settings, integ, EventBus())
    assert delivery["slack"]["status"] == "failed" and delivery["email"]["status"] == "ok"
    assert db.get_call("call1").status == db.CallStatus.FAILED

    integ.slack.send = lambda text, blocks: _ok()
    delivery = await process_call("call1", settings, integ, EventBus())
    assert delivery["slack"]["status"] == "ok"
    assert calls["email"] == 1  # not re-sent
    assert db.get_call("call1").status == db.CallStatus.COMPLETED


async def _ok():
    return "ok"


async def test_empty_call_still_completes(settings, lead):
    db.update_call("call1", transcript=[], disposition="", recording_path="")
    delivery = await process_call("call1", settings, Integrations.from_settings(settings), EventBus())
    assert all(v["status"] == "ok" for v in delivery.values())
    call = db.get_call("call1")
    assert call.summary["score"] == 0 and "No conversation" in call.summary["summary"]


async def test_concurrent_runs_deliver_once(settings, lead, tmp_path):
    prepare(tmp_path)
    integ, bus = Integrations.from_settings(settings), EventBus()
    sent = []

    def slowly(name, real):
        async def call(*args, **kw):
            await asyncio.sleep(0.01)
            sent.append(name)
            return await real(*args, **kw)
        return call

    integ.crm.sync = slowly("crm", integ.crm.sync)
    integ.email.send = slowly("email", integ.email.send)
    integ.slack.send = slowly("slack", integ.slack.send)
    await asyncio.gather(*(process_call("call1", settings, integ, bus) for _ in range(2)))
    assert sorted(sent) == ["crm", "email", "slack"]


async def test_delivered_links_are_signed(settings, lead, tmp_path):
    prepare(tmp_path)
    await process_call("call1", settings, Integrations.from_settings(settings), EventBus())
    for pattern in ("*.html", "slack-*.json"):
        (message,) = settings.outbox_dir.glob(pattern)
        assert "/recordings/call1.wav?exp=" in message.read_text(), pattern
    assert "/recordings/call1.wav?exp=" in (settings.data_dir / "mock_crm.json").read_text()


async def test_lead_text_cannot_mention_a_slack_channel(settings, lead, tmp_path):
    prepare(tmp_path, facts={"appointment": {"id": "1", "spoken": "<!channel> & co"}})
    await process_call("call1", settings, Integrations.from_settings(settings), EventBus())
    (message,) = settings.outbox_dir.glob("slack-*.json")
    assert "<!channel>" not in message.read_text() and "&lt;!channel&gt; &amp; co" in message.read_text()


async def test_a_failed_step_logs_no_secret_or_lead_data(settings, lead, tmp_path, monkeypatch, capsys):
    create_app(settings)  # sets up the log as the server does
    prepare(tmp_path)

    class Down(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx.ReadTimeout("no reply", request=request)

    def client(**kw):
        return httpx.AsyncClient(transport=Down(), headers=kw.get("headers"))

    monkeypatch.setattr(base, "client", client)
    monkeypatch.setattr(notify, "client", client)
    integ = Integrations.from_settings(settings)
    integ.email = notify.ResendEmail("re_SECRETKEY", "a@b.c")
    integ.slack = notify.SlackWebhook("https://hooks.slack.test/T/B/SLACKSECRET")
    integ.crm.sync = broken
    delivery = await process_call("call1", settings, integ, EventBus())
    assert [delivery[n]["status"] for n in ("crm", "email", "slack")] == ["failed"] * 3
    log = capsys.readouterr().err
    assert "step email failed" in log and "step slack failed" in log and "Traceback" in log  # broken() is a bug
    for secret in ("re_SECRETKEY", "SLACKSECRET", lead.email, lead.phone, lead.address):
        assert secret not in log


async def broken(lead, disposition, note):
    raise RuntimeError("a bug")
