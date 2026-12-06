from leadagent import db
from leadagent.events import EventBus
from leadagent.integrations import Integrations
from leadagent.postcall import process_call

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
