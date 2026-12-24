"""Twilio requests, TwiML and signed callbacks, against a fake network. No live call is made."""

import asyncio
import logging
from xml.etree import ElementTree

import httpx
import pytest
from sqlmodel import select
from twilio.http import HttpClient
from twilio.http.response import Response
from twilio.request_validator import RequestValidator

from leadagent import db
from leadagent.agent.disclosure import opening_text
from leadagent.agent.tools import run_tool
from leadagent.integrations import Integrations
from leadagent.integrations.base import IntegrationError
from leadagent.integrations.telephony import (
    RecordingMockTelephony,
    TwilioTelephony,
    say_and_hangup_twiml,
    transfer_twiml,
    whisper_twiml,
)
from leadagent.server import create_app
from leadagent.voice_api import SORRY

PUBLIC, CLOSER = "https://agent.example.com", "+16025550100"


# ---------------------------------------------------------------- Twilio REST


class FakeTwilio(HttpClient):
    def __init__(self):
        super().__init__(logging.getLogger("twilio"), False)
        self.requests, self.reply = [], Response(201, '{"sid": "CA1", "status": "queued"}')

    def request(self, method, url, params=None, data=None, *args, **kw):
        self.requests.append((method, url, data))
        return self.reply


@pytest.fixture
def twilio():
    telephony = TwilioTelephony("AC1", "token", "+16025550199", PUBLIC, "wss://agent.example.com")
    telephony._client.http_client = network = FakeTwilio()
    return telephony, network


async def test_place_call_asks_for_machine_detection(twilio):
    telephony, network = twilio
    assert await telephony.place_call("+16025550142", "c1", "secret-token") == "CA1"
    [(_, url, data)] = network.requests
    assert url.endswith("/Calls.json")
    assert (data["MachineDetection"], data["AsyncAmd"]) == ("Enable", "true")
    assert data["AsyncAmdStatusCallback"] == f"{PUBLIC}/twilio/amd/c1"
    assert data["AsyncAmdStatusCallbackMethod"] == "POST"
    assert "secret-token" in data["Twiml"]
    ElementTree.fromstring(data["Twiml"])


def test_waiting_for_the_greeting_changes_the_detection():
    telephony = TwilioTelephony("AC1", "t", "+16025550199", PUBLIC, "wss://x", wait_for_greeting=True)
    assert telephony.machine_detection == "DetectMessageEnd"


async def test_hangup_transfer_and_message_requests(twilio):
    telephony, network = twilio
    await telephony.hangup("CA1")
    await telephony.transfer("CA1", CLOSER, "c1")
    await telephony.leave_message("CA1", "Tom & Co")
    hangup, transfer, message = (data for _, _, data in network.requests)
    assert hangup["Status"] == "completed"
    assert ElementTree.fromstring(transfer["Twiml"]).find("Dial/Number").text == CLOSER
    assert ElementTree.fromstring(message["Twiml"]).find("Say").text == "Tom & Co"


@pytest.mark.parametrize("status, code, raises", [(404, 20404, False), (400, 21220, False), (500, 20500, True)])
async def test_hanging_up_an_ended_call_is_fine(twilio, status, code, raises):
    telephony, network = twilio
    network.reply = Response(status, f'{{"code": {code}, "message": "x", "status": {status}}}')
    if raises:
        with pytest.raises(IntegrationError):
            await telephony.hangup("CA1")
    else:
        await telephony.hangup("CA1")
    with pytest.raises(IntegrationError):
        await telephony.transfer("CA1", CLOSER, "c1")


# --------------------------------------------------------------------- TwiML


def test_transfer_twiml():
    root = ElementTree.fromstring(transfer_twiml(CLOSER, "c1", PUBLIC))
    dial = root.find("Dial")
    assert root[0].tag == "Say" and dial.attrib == {"timeout": "20", "action": f"{PUBLIC}/twilio/transfer/c1"}
    assert dial.find("Number").attrib == {"url": f"{PUBLIC}/twilio/whisper/c1"}


def test_awkward_text_is_escaped():
    text = "A & B <x> \"q\" 'p'"
    assert ElementTree.fromstring(say_and_hangup_twiml(text)).find("Say").text == text
    assert text in ElementTree.fromstring(whisper_twiml(text, f"{PUBLIC}/a?b=1&c=2")).find("Gather/Say").text


# ----------------------------------------------------------- signed callbacks


class Pipeline:
    """Stands in for the voice pipeline: a short conversation, held until the call is ended."""

    def __init__(self):
        self.ended, self.reasons = asyncio.Event(), []

    async def __call__(self, session, transport):
        async def end_call(reason="agent"):
            self.reasons.append(reason)
            self.ended.set()

        session.end_call = end_call
        await session.add_transcript("lead", "Hello, I own my home.")
        await self.ended.wait()


class Phone:
    """The app with one live phone call, and Twilio's side of it."""

    def __init__(self, app, lead):
        self.app, self.lead, self.calls = app, lead, app.state.s.calls
        self.telephony, self.settings = app.state.s.integrations.telephony, app.state.s.settings
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8000")

    async def start(self):
        self.calls.converse = self.pipeline = Pipeline()
        result = await self.calls.start(self.lead.id, "phone")
        assert result.status == "dialing", result.reason
        self.id, self.session = result.call_id, self.calls.sessions[result.call_id]
        self.token = self.session.stream_token
        self.calls.spawn(self.calls.run(self.session, "transport"))
        await asyncio.sleep(0.02)

    async def twilio(self, route, *, secret="twilio-secret", **form):
        path = f"/twilio/{route}/{self.id}"
        signature = RequestValidator(secret).compute_signature(PUBLIC + path, form)
        return await self.http.post(path, data=form, headers={"X-Twilio-Signature": signature})

    async def xml(self, route, **form):
        response = await self.twilio(route, **form)
        assert response.status_code == 200, response.text
        return ElementTree.fromstring(response.text)

    async def transfer(self):
        r = await run_tool(self.session, "transfer_to_human", {"reason": "price & <roof>"})
        assert r["ok"]
        await self.session.end_call(reason="transfer_to_human")

    async def row(self):
        self.pipeline.ended.set()
        await self.calls.idle()
        return db.get_call(self.id)

    def slack(self):
        files = list(self.settings.outbox_dir.glob("*slack*"))
        return " ".join(f.read_text() for f in files)


@pytest.fixture
async def phone(settings, database, frozen_clock, give_consent):
    settings.public_base_url, settings.twilio_auth_token = PUBLIC, "twilio-secret"
    settings.twilio_validate_signatures = True
    settings.transfer_number, settings.dnc_registry_policy = CLOSER, "optional"
    integrations = Integrations.from_settings(settings)
    integrations.telephony = RecordingMockTelephony()
    app = create_app(settings, clock=frozen_clock, integrations=integrations)
    with db.session_scope() as s:
        lead = db.Lead(name="A&B<x> Lopez", phone="+16025550142", email="m@example.com", state="AZ",
                       timezone="America/Phoenix")
        s.add(lead)
        s.commit()
    give_consent(lead)
    phone = Phone(app, lead)
    await phone.start()
    yield phone
    phone.pipeline.ended.set()
    await phone.calls.idle()
    await phone.http.aclose()


async def test_stream_token_is_sent_to_twilio_and_never_in_an_event(phone):
    assert phone.token and phone.telephony.ops("place_call")[0]["stream_token"] == phone.token
    await phone.row()
    with db.session_scope() as s:
        events = s.exec(select(db.Event).where(db.Event.call_id == phone.id)).all()
    assert events and phone.token not in str([e.data for e in events])


@pytest.mark.parametrize("route", ["amd", "whisper", "whisper-accept", "transfer"])
async def test_unsigned_callbacks_are_refused(phone, route):
    assert (await phone.twilio(route, secret="wrong", AnsweredBy="machine_start", Digits="1")).status_code == 403
    assert phone.pipeline.reasons == []


@pytest.mark.parametrize("answered_by", ["machine_start", "machine_end_beep", "fax"])
async def test_machine_is_hung_up_without_a_message(phone, answered_by):
    assert (await phone.twilio("amd", AnsweredBy=answered_by)).status_code == 204
    call = await phone.row()
    assert call.outcome == "voicemail" and phone.pipeline.reasons == ["voicemail"]
    assert len(phone.telephony.ops("hangup")) == 1 and phone.telephony.ops("leave_message") == []


async def test_message_policy_without_a_tollfree_number_still_hangs_up(phone):
    phone.settings.voicemail_policy, phone.settings.callback_number = "message", "+16025550111"
    await phone.twilio("amd", AnsweredBy="machine_end_beep")
    assert phone.telephony.ops("leave_message") == [] and len(phone.telephony.ops("hangup")) == 1


async def test_voicemail_message_has_every_part_and_no_lead_data(phone):
    settings = phone.settings
    settings.voicemail_policy, settings.seller_name = "message", "SunPeak Solar"
    settings.callback_number, settings.tollfree_optout_number = "+16025550111", "+18005550122"
    await phone.twilio("amd", AnsweredBy="machine_end_beep")
    [message] = phone.telephony.ops("leave_message")
    for part in ("SunPeak Solar", "artificial voice", "+16025550111", "+18005550122"):
        assert part in message["text"]
    assert "Lopez" not in message["text"] and "A&B" not in message["text"]
    assert opening_text(settings, phone.lead) not in message["text"]


@pytest.mark.parametrize("answered_by", ["human", "unknown", ""])
async def test_people_are_not_interrupted(phone, answered_by):
    assert (await phone.twilio("amd", AnsweredBy=answered_by)).status_code == 204
    assert phone.pipeline.reasons == [] and phone.telephony.ops("hangup") == []
    assert (await phone.row()).outcome == "answered"


async def test_accepted_transfer(phone):
    phone.session.facts.update(address={"state": "NV"}, monthly_bill_usd=210.0)
    await phone.transfer()
    whisper = await phone.xml("whisper")
    said = whisper.find("Gather/Say").text
    for part in ("A&B<x>", "NV", "210", "price & <roof>", "Press 1"):
        assert part in said
    assert "Lopez" not in said and whisper.find("Gather").get("action") == f"{PUBLIC}/twilio/whisper-accept/{phone.id}"
    assert whisper[-1].tag == "Hangup"

    accepted = await phone.xml("whisper-accept", Digits="1")
    assert accepted.find("Hangup") is None  # ending without one is what joins the two
    after = await phone.xml("transfer", DialCallStatus="completed")
    assert [e.tag for e in after] == ["Hangup"]
    call = await phone.row()
    assert call.disposition == "transferred" and phone.telephony.ops("hangup") == []
    assert (await phone.app.state.s.integrations.crm.lookup("", phone.lead.phone)).status == "CONNECTED"


@pytest.mark.parametrize("press, dial_status, result", [
    (None, "no-answer", "no_answer"),
    (None, "busy", "no_answer"),
    (None, "failed", "failed"),
    (None, "completed", "no_answer"),  # voicemail picked up, or nobody pressed a key
    ("2", "completed", "no_answer"),
])
async def test_transfer_nobody_accepts(phone, press, dial_status, result):
    await phone.transfer()
    if press:
        assert [e.tag for e in await phone.xml("whisper-accept", Digits=press)] == ["Hangup"]
    fallback = await phone.xml("transfer", DialCallStatus=dial_status)
    assert [e.tag for e in fallback] == ["Say", "Hangup"] and fallback.find("Say").text == SORRY
    call = await phone.row()
    assert (call.disposition, call.facts["transfer"]["status"]) == ("callback", result)
    assert "call back" in phone.slack()


async def test_a_key_press_after_giving_up_is_too_late(phone):
    await phone.transfer()
    await phone.xml("transfer", DialCallStatus="no-answer")
    late = await phone.xml("whisper-accept", Digits="1")
    assert late.find("Hangup") is not None
    assert (await phone.row()).disposition == "callback"


async def test_unknown_call_is_404(phone):
    phone.id = "nope"
    for route in ("amd", "whisper", "whisper-accept", "transfer"):
        assert (await phone.twilio(route, Digits="1")).status_code == 404
