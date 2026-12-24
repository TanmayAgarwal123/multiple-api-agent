"""Who can reach what. The route tests walk the real app, so a new unprotected route fails them."""

import contextlib
import stat
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from loguru import logger
from sqlmodel import select
from starlette.websockets import WebSocketDisconnect
from twilio.request_validator import RequestValidator

from leadagent import db, security
from leadagent.config import Settings
from leadagent.integrations import Integrations
from leadagent.server import create_app, startup_line

PUBLIC = "https://demo.ngrok.app"
# Every route that works without operator credentials, and what protects it instead.
OPEN_ROUTES = {
    ("GET", "/"), ("GET", "/healthz"), ("POST", "/api/login"),  # nothing: no data behind them
    ("POST", "/api/intake/{campaign_id}"),  # HMAC, tests/test_intake.py
}
TWILIO_PREFIX = "/twilio/"  # signature


def walk(routes):
    for route in routes:
        if hasattr(route, "original_router"):  # an included router
            yield from walk(route.original_router.routes)
        elif hasattr(route, "path"):
            yield route


def http_routes(app):
    return sorted({(m, r.path) for r in walk(app.routes) for m in (getattr(r, "methods", None) or ()) if m != "HEAD"})


def unprotected(client, method, path):
    """True unless the route answers 401 (operator) or, under /twilio/, 403 (signature)."""
    url = path.replace("{campaign_id}", "1").replace("{lead_id}", "1").replace("{call_id}", "call1")
    expected = 403 if path.startswith(TWILIO_PREFIX) else 401
    return client.request(method, url).status_code != expected


APP = create_app(Settings(_env_file=None, force_mocks=True, api_token="x" * 24))


@pytest.fixture
def app(settings, telephony, frozen_clock):
    """The app with a phone network and a public URL that differs from the test client's host."""
    settings.public_base_url, settings.twilio_auth_token = PUBLIC, "twilio-secret"
    settings.dnc_registry_policy = "optional"
    integrations = Integrations.from_settings(settings)
    integrations.telephony = telephony
    return create_app(settings, clock=frozen_clock, integrations=integrations)


@pytest.fixture
def anonymous(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def operator(anonymous):
    """The same client with the operator's token, so both use one event loop."""

    class Operator:
        def get(self, url):
            return anonymous.get(url, headers={"Authorization": "Bearer test-token-0123456789abcdef"})

        def post(self, url, json):
            return anonymous.post(url, json=json, headers={"Authorization": "Bearer test-token-0123456789abcdef"})

    return Operator()


# ------------------------------------------------------------------- routes


@pytest.mark.parametrize("method, path", [r for r in http_routes(APP) if r not in OPEN_ROUTES])
def test_route_needs_credentials(anonymous, method, path):
    assert not unprotected(anonymous, method, path)


def test_a_forgotten_check_is_noticed(app, anonymous):
    app.add_api_route("/api/new", lambda: {}, methods=["GET"])
    assert ("GET", "/api/new") in http_routes(app) and unprotected(anonymous, "GET", "/api/new")


def test_the_walk_sees_every_router():
    paths = {path for _, path in http_routes(APP)}
    assert {"/api/leads", "/api/dnc", "/recordings/{call_id}.wav", "/twilio/status/{call_id}"} <= paths
    assert {r.path for r in walk(APP.routes) if type(r).__name__.endswith("WebSocketRoute")} == {
        "/ws/twilio", "/ws/events"}


@pytest.mark.parametrize("path", ["/", "/healthz", "/static/app.js"])
def test_public_pages(anonymous, path):
    assert anonymous.get(path).status_code == 200


# -------------------------------------------------------------------- token


def test_localhost_gets_no_exception_when_the_token_is_blank(settings, frozen_clock):
    settings.api_token = ""
    with TestClient(create_app(settings, clock=frozen_clock), base_url="http://localhost", client=("127.0.0.1", 1)) as c:
        assert c.get("/api/leads").status_code == 401
        assert c.get("/api/leads", headers={"Authorization": "Bearer "}).status_code == 401
        path = settings.data_dir / "api_token"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        token = path.read_text().strip()
        assert len(token) >= 43  # 32 random bytes
        assert c.get("/api/leads", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_generated_token_survives_a_restart_and_is_kept_private(tmp_path):
    first = security.ensure_api_token(Settings(_env_file=None, data_dir=tmp_path))
    (tmp_path / "api_token").chmod(0o644)
    assert security.ensure_api_token(Settings(_env_file=None, data_dir=tmp_path)) == first
    assert stat.S_IMODE((tmp_path / "api_token").stat().st_mode) == 0o600


def test_startup_line_says_where_the_token_is_but_not_what_it_is(settings):
    line = startup_line(settings, token_from_file=True)
    assert "http://localhost:8000" in line and str(settings.api_token_path) in line
    assert "test-token-0123456789abcdef" not in line + startup_line(settings, token_from_file=False)


def test_a_short_token_is_refused_at_startup(settings, frozen_clock):
    """Bearer guesses are not rate limited, so the token has to be too long to guess."""
    settings.api_token = "x" * 23
    with pytest.raises(ValueError, match="API_TOKEN"), TestClient(create_app(settings, clock=frozen_clock)):
        pass


@pytest.mark.parametrize("number, warned", [("+1602555014", True), ("+16025550142 ext 5", True), ("+16025550142", False),
                                            ("", False)])
def test_a_bad_transfer_number_is_reported_at_startup(settings, frozen_clock, capsys, number, warned):
    settings.transfer_number = number
    with TestClient(create_app(settings, clock=frozen_clock)):
        pass
    assert ("TRANSFER_NUMBER" in capsys.readouterr().err) is warned


def test_the_same_number_cannot_be_added_twice(operator):
    body = {"name": "New", "phone": "(602) 555-0177", "state": "AZ"}
    assert operator.post("/api/leads", json=body).json()["phone"] == "+16025550177"
    again = operator.post("/api/leads", json={**body, "phone": "602-555-0177", "state": "CA"})
    assert again.status_code == 409 and "already" in again.json()["detail"]


# -------------------------------------------------------------------- login


def test_login_cookie_works_and_expires(anonymous, frozen_clock):
    response = anonymous.post("/api/login", json={"token": "test-token-0123456789abcdef"})
    cookie = response.headers["set-cookie"]
    for part in ("HttpOnly", "SameSite=strict", "Secure"):
        assert part in cookie
    assert "test-token-0123456789abcdef" not in cookie
    value = response.cookies[security.SESSION_COOKIE]

    def leads(cookie):
        return anonymous.get("/api/leads", headers={"Cookie": f"{security.SESSION_COOKIE}={cookie}"}).status_code

    exp, sig = value.split(".")
    assert leads(value) == 200
    assert leads(f"{int(exp) + 1}.{sig}") == leads(exp) == leads("") == 401
    frozen_clock.advance(seconds=security.SESSION_TTL_S)
    assert leads(value) == 401


def test_login_is_rate_limited(anonymous, frozen_clock):
    codes = [anonymous.post("/api/login", json={"token": f"guess{i}"}).status_code for i in range(11)]
    assert codes == [401] * 10 + [429]
    assert anonymous.post("/api/login", json={"token": "test-token-0123456789abcdef"}).status_code == 429
    frozen_clock.advance(seconds=60)
    assert anonymous.post("/api/login", json={"token": "test-token-0123456789abcdef"}).status_code == 200


# ------------------------------------------------------------ event stream


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer wrong"},
    {"Authorization": "Bearer test-token-0123456789abcdef", "Origin": "https://evil.example"},
    {"Authorization": "Bearer test-token-0123456789abcdef", "Origin": "null"},
    {"Authorization": "Bearer test-token-0123456789abcdef", "Origin": f"{PUBLIC}.evil.example"},
])
def test_event_stream_is_refused(anonymous, app, headers):
    with pytest.raises(WebSocketDisconnect) as closed, anonymous.websocket_connect("/ws/events", headers=headers):
        pass
    assert closed.value.code == 1008
    assert app.state.s.bus._subscribers == set()


@pytest.mark.parametrize("origin", [None, PUBLIC, "http://localhost:8000"])
def test_event_stream_for_the_operator(anonymous, app, origin):
    headers = {"Authorization": "Bearer test-token-0123456789abcdef"} | ({"Origin": origin} if origin else {})
    with anonymous.websocket_connect("/ws/events", headers=headers) as ws:
        anonymous.portal.call(app.state.s.bus.publish, "call1", "ping")
        assert ws.receive_json()["kind"] == "ping"


# --------------------------------------------------------------- recordings


@pytest.fixture
def recorded(anonymous, settings):
    """A finished call with a recording."""
    wav = settings.recordings_dir / "rec1.wav"
    wav.write_bytes(b"RIFF")
    with db.session_scope() as s:
        for call_id in ("rec1", "rec2"):
            s.add(db.Call(id=call_id, lead_id=1, status=db.CallStatus.COMPLETED, recording_path=str(wav)))
        s.commit()


def test_signed_recording_link(anonymous, settings, frozen_clock, recorded):
    url = security.signed_recording_url(settings, "rec1", now=frozen_clock())
    assert url.startswith(f"{PUBLIC}/recordings/rec1.wav?")
    path = url.removeprefix(PUBLIC)
    assert anonymous.get(path).content == b"RIFF"
    last = "0" if path[-1] != "0" else "1"
    exp = path.split("exp=")[1].split("&")[0]
    for bad in (path.replace("rec1", "rec2"), path[:-1] + last, path.replace(exp, str(int(exp) + 1)),
                "/recordings/rec1.wav?exp=x&sig=%C3%A9"):
        assert anonymous.get(bad).status_code == 403
    assert anonymous.get("/recordings/rec1.wav").status_code == 401
    frozen_clock.advance(days=7)
    assert anonymous.get(path).status_code == 403


def test_operator_needs_no_signature_for_recordings(operator, recorded):
    assert operator.get("/recordings/rec1.wav").content == b"RIFF"


# ------------------------------------------------------------------- leads


@pytest.mark.parametrize("extra", [{"consent": True}, {"timezone": "America/Phoenix"}, {"timezone_verified": True}])
def test_lead_api_does_not_accept_consent_or_timezone(operator, extra):
    body = {"name": "New", "phone": "+16025550177", "state": "AZ"}
    assert operator.post("/api/leads", json=body | extra).status_code == 422
    created = operator.post("/api/leads", json=body).json()
    assert created["callable"] is False


# ------------------------------------------------------------------- Twilio


@pytest.fixture
def ringing(anonymous, app, operator, give_consent):
    """A phone call that has been placed but not answered."""
    with db.session_scope() as s:
        lead = db.Lead(name="Pat Doe", phone="+16025550188", state="AZ", timezone="America/Phoenix")
        s.add(lead)
        s.commit()
    give_consent(lead)

    async def converse(session, transport):
        app.state.connected.append(session.call_id)
        await session.add_transcript("lead", "Hello")

    app.state.connected = []
    app.state.s.calls.converse = converse
    result = operator.post("/api/calls", json={"lead_id": lead.id, "mode": "phone"}).json()
    assert result["status"] == "dialing", result
    return app.state.s.calls.sessions[result["call_id"]]


def signature(url, params, secret="twilio-secret"):
    return {"X-Twilio-Signature": RequestValidator(secret).compute_signature(url, params)}


def test_unsigned_twilio_status_changes_nothing(anonymous, app, ringing):
    path, form = f"/twilio/status/{ringing.call_id}", {"CallStatus": "busy", "CallSid": ringing.twilio_sid}
    before = db.get_call(ringing.call_id)
    for headers in ({}, {"X-Twilio-Signature": "nonsense"}, signature(PUBLIC + path, form, "other-secret"),
                    signature(PUBLIC + path, {**form, "CallStatus": "completed"}),
                    signature("http://testserver" + path, form)):
        assert anonymous.post(path, data=form, headers=headers).status_code == 403
    assert db.get_call(ringing.call_id) == before
    assert app.state.s.calls.sessions[ringing.call_id] is ringing


def test_signed_twilio_status_is_accepted_on_another_host(anonymous, app, ringing):
    path, form = f"/twilio/status/{ringing.call_id}?a=1", {"CallStatus": "busy", "CallSid": ringing.twilio_sid}
    assert anonymous.post(path, data=form, headers=signature(PUBLIC + path, form)).status_code == 200
    anonymous.portal.call(app.state.s.calls.idle)
    call = db.get_call(ringing.call_id)
    assert (call.status, call.outcome) == (db.CallStatus.NO_ANSWER, "busy") and app.state.s.calls.sessions == {}


@pytest.mark.parametrize("mocks, validate, token, expected", [
    (True, False, "", 200),  # the only way to switch the check off
    (False, False, "", 403), (True, True, "", 403), (False, False, "twilio-secret", 403),
])
def test_signature_check_cannot_be_switched_off_for_real_calls(anonymous, settings, mocks, validate, token, expected):
    settings.force_mocks, settings.twilio_validate_signatures = mocks, validate
    settings.twilio_auth_token = token
    assert anonymous.post("/twilio/status/x", data={"CallStatus": "busy"}).status_code == expected


@pytest.fixture
def serializers(monkeypatch):
    """Arguments of every TwilioFrameSerializer that gets built."""
    import pipecat.serializers.twilio as module

    built, real = [], module.TwilioFrameSerializer

    class Spy(real):
        def __init__(self, **kw):
            built.append(kw)
            super().__init__(**kw)

    monkeypatch.setattr(module, "TwilioFrameSerializer", Spy)
    return built


def stream(client, call_id, token, call_sid):
    """Connect a media stream the way Twilio does; returns the close code."""
    with client.websocket_connect("/ws/twilio") as ws, contextlib.suppress(WebSocketDisconnect):
        ws.send_json({"event": "connected", "protocol": "Call"})
        ws.send_json({"event": "start", "streamSid": "MZ1", "start": {
            "streamSid": "MZ1", "callSid": call_sid, "customParameters": {"call_id": call_id, "stream_token": token}}})
        return ws.receive()["code"]


def test_media_stream_joins_its_call_once(anonymous, app, ringing, serializers):
    call_id, token, sid = ringing.call_id, ringing.stream_token, ringing.twilio_sid
    lines = []
    sink = logger.add(lines.append, level="TRACE")
    try:
        stream(anonymous, call_id, token, sid)
    finally:
        logger.remove(sink)
    assert app.state.connected == [call_id]
    (kw,) = serializers
    assert (kw["call_sid"], kw["stream_sid"], kw["params"].auto_hang_up) == (sid, "MZ1", False)
    assert token not in "".join(lines)
    with db.session_scope() as s:
        assert token not in "".join(str(e.data) for e in s.exec(select(db.Event)))


def test_media_stream_token_is_single_use(anonymous, app, ringing, serializers):
    token = ringing.stream_token
    assert stream(anonymous, ringing.call_id, token, "CAother") == 1008
    assert stream(anonymous, ringing.call_id, token, ringing.twilio_sid) == 1008
    assert serializers == [] and app.state.connected == []


@pytest.mark.parametrize("case", ["unknown call", "wrong token", "no token", "browser call", "attached", "SID mismatch"])
def test_media_stream_is_refused(anonymous, app, ringing, serializers, case):
    call_id, token, sid = ringing.call_id, ringing.stream_token, ringing.twilio_sid
    if case == "unknown call":
        call_id = "nope"
    elif case in ("wrong token", "no token"):
        token = "wrong" if case == "wrong token" else ""
    elif case == "browser call":
        ringing.mode = "browser"
    elif case == "attached":
        ringing.attached = True
    else:
        sid = "CAother"
    assert stream(anonymous, call_id, token, sid) == 1008
    assert serializers == [] and app.state.connected == []


@pytest.mark.parametrize("message", [{"event": "start"}, {"event": "start", "start": "x"}, [1], {"event": "media"}])
def test_malformed_stream_start_is_refused(anonymous, serializers, message):
    with anonymous.websocket_connect("/ws/twilio") as ws:
        for _ in range(3):
            with contextlib.suppress(Exception):
                ws.send_json(message)
        assert ws.receive()["code"] == 1008
    assert serializers == []


async def test_stream_waits_for_the_call_sid(app, ringing):
    """Twilio may connect the stream before place_call has returned."""
    import asyncio

    calls, sid = app.state.s.calls, ringing.twilio_sid
    ringing.twilio_sid = ""
    attaching = asyncio.create_task(calls.attach_phone(ringing.call_id, ringing.stream_token, sid))
    await asyncio.sleep(0.1)
    assert not attaching.done()
    ringing.twilio_sid = sid
    assert await attaching is ringing


def test_origin_of_a_malformed_url(settings):
    for origin in ("https://example.com:99999999", "http://[bad"):
        assert not security.origin_allowed(settings, origin)
    assert security.origin_allowed(settings, "http://127.0.0.1:8000")


def test_recording_link_ttl(settings, frozen_clock):
    url = security.signed_recording_url(settings, "a", ttl_s=60, now=frozen_clock())
    exp, sig = url.split("exp=")[1].split("&sig=")
    assert security.recording_link_ok(settings, "a", exp, sig, frozen_clock() + timedelta(seconds=59))
    assert not security.recording_link_ok(settings, "a", exp, sig, frozen_clock() + timedelta(seconds=60))
