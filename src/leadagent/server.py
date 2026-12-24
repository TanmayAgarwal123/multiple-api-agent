"""HTTP/WebSocket API, Twilio media-stream endpoint and the dashboard.

Routes are thin: the call lifecycle is in calls.py and access control in security.py. A route that is
not on `public` needs the operator token, except where another check is named next to it.
"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel, ConfigDict
from sqlmodel import col, select

from leadagent import campaign_api, compliance_api, db, intake, logs, security, voice_api
from leadagent.calls import MODES, CallService, RetryRefused
from leadagent.campaign import CampaignRunner
from leadagent.compliance import E164, evaluate_lead, normalize_phone, resolve_timezone
from leadagent.config import Settings, get_settings
from leadagent.events import EventBus, serialize_event
from leadagent.integrations import Integrations
from leadagent.security import require_operator, require_twilio
from leadagent.seed import seed

STATIC = Path(__file__).parent / "static"
PORT = 8000
STREAM_START_TIMEOUT_S = 10


class State:
    """Shared by every router as `request.app.state.s`."""

    def __init__(self, settings: Settings, clock: db.Clock, integrations: Integrations | None):
        self.settings = settings
        self.clock = clock  # fixed at construction: CallService and CampaignRunner hold the same one
        self.integrations = integrations or Integrations.from_settings(settings)
        self.bus = EventBus()
        self.calls = CallService(settings, self.integrations, self.bus, clock)
        self.campaigns = CampaignRunner(self.calls, clock, settings)
        self.logins = security.LoginLimiter(clock)
        self.webrtc = None


class Login(BaseModel):
    token: str


class NewCall(BaseModel):
    lead_id: int
    mode: str = "browser"  # browser | phone | simulated


class NewLead(BaseModel):
    """Consent and a verified timezone cannot be claimed here; consent comes from ConsentRecord."""

    model_config = ConfigDict(extra="forbid")

    name: str
    phone: str
    email: str = ""
    address: str = ""
    state: str = ""
    notes: str = ""


def startup_line(settings: Settings, token_from_file: bool) -> str:
    host = "localhost" if settings.host in ("127.0.0.1", "0.0.0.0", "::", "::1") else settings.host
    where = f"in {settings.api_token_path.resolve()}" if token_from_file else "the API_TOKEN you set"
    return f"Dashboard: http://{host}:{PORT}  |  Access token: {where}"


async def _stream_start(websocket: WebSocket) -> dict[str, Any]:
    """Twilio's `start` message. Pipecat's own parser is not used: it logs the stream token at DEBUG."""
    async with asyncio.timeout(STREAM_START_TIMEOUT_S):
        for _ in range(3):  # `connected` comes first
            message = await websocket.receive_json()
            if message.get("event") == "start":
                return message["start"]
    raise ValueError("no start message")


def create_app(
    settings: Settings | None = None, *, clock: db.Clock = db.utcnow, integrations: Integrations | None = None
) -> FastAPI:
    settings = settings or get_settings()
    logs.configure()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.init_db(settings.db_path)
        seed(settings)
        settings.recordings_dir.mkdir(parents=True, exist_ok=True)
        token_from_file = not settings.api_token
        security.ensure_api_token(settings)
        logger.info(f"integrations: {state.integrations.modes()} | voice ready: {settings.voice_ready}")

        if settings.transfer_number and not E164.fullmatch(settings.transfer_number):
            logger.warning("TRANSFER_NUMBER is not a valid number like +16025550100, so calls cannot be transferred")

        if recovered := await state.calls.recover(wait=False):
            logger.warning(f"finishing {recovered} call(s) left over from the last run")
        background = [asyncio.create_task(state.calls.sweep_forever())]
        try:
            state.campaigns.reconcile()  # needs the results recover() just settled
        except Exception:  # dialing from an unreconciled queue could call someone twice
            logger.exception("campaigns are off: the queue could not be reconciled")
        else:
            background.append(asyncio.create_task(state.campaigns.run_forever()))
        print(startup_line(settings, token_from_file), flush=True)
        try:
            yield
        finally:
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            await state.calls.close()

    # No docs or schema routes: they would list the API to anyone with the URL.
    app = FastAPI(title="SunPeak voice agent", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.s = state = State(settings, clock, integrations)
    public = APIRouter()
    operator = APIRouter(dependencies=[Depends(require_operator)])

    # ------------------------------------------------------------------ public
    @public.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @public.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    @public.post("/api/login")
    async def login(body: Login, response: Response) -> dict[str, bool]:
        state.logins.check(settings, body.token)
        response.set_cookie(
            security.SESSION_COOKIE, security.session_cookie(settings, state.clock()), max_age=security.SESSION_TTL_S,
            httponly=True, samesite="strict", secure=settings.public_base_url.startswith("https://"),
        )
        return {"ok": True}

    # ------------------------------------------------------------------ status
    @operator.get("/api/status")
    async def status() -> dict[str, Any]:
        return {
            "company": settings.company_name,
            "agent": settings.agent_name,
            "voice_ready": settings.voice_ready,
            "voice": {
                "anthropic": bool(settings.anthropic_api_key),
                "deepgram": bool(settings.deepgram_api_key),
                "cartesia": bool(settings.cartesia_api_key),
            },
            "integrations": state.integrations.modes(),
            "phone_ready": state.integrations.telephony.mode != "mock",
            "live_calls": list(state.calls.sessions),
        }

    # ------------------------------------------------------------------- leads
    def lead_view(lead: db.Lead, now: datetime) -> dict[str, Any]:
        result = evaluate_lead(lead, settings, now=now, mode="phone")
        tz = resolve_timezone(lead)
        return {
            **lead.model_dump(mode="json"),
            "local_time": now.astimezone(tz).strftime("%-I:%M %p") if tz else None,
            "callable": result.allowed,
            "compliance": result.as_dicts(),
        }

    @operator.get("/api/leads")
    async def list_leads() -> list[dict[str, Any]]:
        now = state.clock()
        with db.session_scope() as s:
            leads = s.exec(select(db.Lead)).all()
        return [lead_view(lead, now) for lead in leads]

    @operator.post("/api/leads")
    async def create_lead(body: NewLead) -> dict[str, Any]:
        phone = normalize_phone(body.phone) or body.phone  # an invalid number is kept, and never callable
        with db.write_session() as s:
            if s.exec(select(db.Lead.id).where(db.Lead.phone == phone)).first() is not None:
                raise HTTPException(409, "a lead with this phone number already exists")
            lead = db.Lead(**body.model_dump() | {"phone": phone}, consent=False, source="api")
            s.add(lead)
        return lead_view(lead, state.clock())

    # ------------------------------------------------------------------- calls
    @operator.get("/api/calls")
    async def list_calls() -> list[dict[str, Any]]:
        with db.session_scope() as s:
            calls = s.exec(select(db.Call).order_by(col(db.Call.created_at).desc()).limit(50)).all()
            leads = {lead.id: lead.name for lead in s.exec(select(db.Lead))}
        return [{**c.model_dump(mode="json"), "lead_name": leads.get(c.lead_id, "?")} for c in calls]

    @operator.get("/api/calls/{call_id}")
    async def get_call(call_id: str) -> dict[str, Any]:
        call = db.get_call(call_id)
        if call is None:
            raise HTTPException(404, "call not found")
        with db.session_scope() as s:
            events = s.exec(select(db.Event).where(db.Event.call_id == call_id).order_by(col(db.Event.id))).all()
        lead = db.get_lead(call.lead_id)
        return {
            **call.model_dump(mode="json"),
            "lead": lead.model_dump(mode="json") if lead else None,
            "events": [serialize_event(e) for e in events],
            "recording_url": f"/recordings/{call_id}.wav" if call.recording_path else None,
        }

    @operator.post("/api/calls")
    async def start_call(body: NewCall) -> dict[str, Any]:
        if body.mode not in MODES:
            raise HTTPException(422, "mode must be 'browser', 'phone' or 'simulated'")
        try:
            result = await state.calls.start(body.lead_id, body.mode)
        except KeyError:
            raise HTTPException(404, "lead not found") from None
        if not result.call_id:
            raise HTTPException(503, result.reason)
        return {"call_id": result.call_id, "status": result.status, "reason": result.reason}

    @operator.post("/api/calls/{call_id}/hangup")
    async def hangup(call_id: str) -> dict[str, str]:
        try:
            await state.calls.hangup(call_id)
        except KeyError:
            raise HTTPException(404, "no live call with that id") from None
        return {"status": "ending"}

    @operator.post("/api/calls/{call_id}/retry")
    async def retry(call_id: str) -> dict[str, Any]:
        try:
            return await state.calls.retry(call_id)
        except KeyError:
            raise HTTPException(404, "call not found") from None
        except RetryRefused as e:
            raise HTTPException(409, str(e)) from None

    # --------------------------------------------------- browser (WebRTC) calls
    @operator.post("/api/offer")
    async def webrtc_offer(call_id: str, request: dict[str, Any]) -> dict[str, Any]:
        from pipecat.transports.base_transport import TransportParams
        from pipecat.transports.smallwebrtc.request_handler import SmallWebRTCRequest, SmallWebRTCRequestHandler
        from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

        session = state.calls.sessions.get(call_id)
        # A pc_id marks a renegotiation of the existing connection, which on_connection never sees.
        if session is None or session.mode != "browser" or (session.attached and not request.get("pc_id")):
            raise HTTPException(404, "no pending browser call with that id")
        if state.webrtc is None:
            state.webrtc = SmallWebRTCRequestHandler()

        async def on_connection(connection) -> None:
            if session.attached:  # a second offer won the race
                await connection.disconnect()
                return
            session.attached = True
            transport = SmallWebRTCTransport(
                webrtc_connection=connection,
                params=TransportParams(audio_in_enabled=True, audio_out_enabled=True),
            )
            state.calls.spawn(state.calls.run(session, transport))

        answer = await state.webrtc.handle_web_request(SmallWebRTCRequest.from_dict(request), on_connection)
        return answer or {}

    # ------------------------------------------------------ Twilio phone calls
    @public.websocket("/ws/twilio")  # checks the call's single-use stream token
    async def twilio_stream(websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            start = await _stream_start(websocket)
            stream_sid, sent = str(start["streamSid"]), start.get("customParameters") or {}
            session = await state.calls.attach_phone(
                str(sent.get("call_id", "")), str(sent.get("stream_token", "")), str(start.get("callSid", "")))
        except WebSocketDisconnect:
            return
        except (TimeoutError, ValueError, KeyError, AttributeError, TypeError):
            session = None
        if session is None:
            logger.warning("refused a media stream that does not belong to a waiting phone call")
            await websocket.close(1008)
            return

        from pipecat.serializers.twilio import TwilioFrameSerializer
        from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport

        serializer = TwilioFrameSerializer(
            stream_sid=stream_sid,
            call_sid=session.twilio_sid,
            # CallService.finish hangs up. The serializer would also cut off a call being transferred.
            params=TwilioFrameSerializer.InputParams(auto_hang_up=False),
        )
        transport = FastAPIWebsocketTransport(
            websocket=websocket,
            params=FastAPIWebsocketParams(
                audio_in_enabled=True, audio_out_enabled=True, add_wav_header=False, serializer=serializer
            ),
        )
        await state.calls.run(session, transport)
        with contextlib.suppress(RuntimeError):  # already closed by either side
            await websocket.close()

    @public.post("/twilio/status/{call_id}")
    async def twilio_status(call_id: str, form: dict[str, str] = Depends(require_twilio)) -> dict[str, bool]:
        await state.calls.twilio_status(call_id, form.get("CallStatus", ""), form.get("CallDuration", ""))
        return {"ok": True}

    # ------------------------------------------------------- dashboard events
    @public.websocket("/ws/events")  # checks the operator and the Origin, before accepting
    async def events_ws(websocket: WebSocket) -> None:
        if not security.is_operator(websocket) or not security.origin_allowed(settings, websocket.headers.get("origin")):
            await websocket.close(1008)
            return
        await websocket.accept()
        q = state.bus.subscribe()
        try:
            while True:
                await websocket.send_json(await q.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            state.bus.unsubscribe(q)

    @public.get("/recordings/{call_id}.wav")  # operator, or a signed link from an email
    async def recording(call_id: str, request: Request, exp: str = "", sig: str = "") -> FileResponse:
        if not security.is_operator(request):
            if not sig:
                raise HTTPException(401, "operator token required")
            if not security.recording_link_ok(settings, call_id, exp, sig, state.clock()):
                raise HTTPException(403, "this link is invalid or has expired")
        call = db.get_call(call_id)
        if call is None or not call.recording_path or not Path(call.recording_path).exists():
            raise HTTPException(404, "no recording")
        return FileResponse(call.recording_path, media_type="audio/wav", filename=f"{call_id}.wav")

    app.include_router(public)
    app.include_router(operator)
    app.include_router(compliance_api.router, dependencies=[Depends(require_operator)])
    app.include_router(campaign_api.router, dependencies=[Depends(require_operator)])
    app.include_router(intake.router)  # checks its own HMAC
    app.include_router(voice_api.router)  # require_twilio on each route
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def main() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(create_app(settings), host=settings.host, port=PORT)


if __name__ == "__main__":
    main()
