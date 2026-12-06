"""HTTP/WebSocket API, Twilio media-stream endpoint and the dashboard."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel
from sqlmodel import col, select

from leadagent import db
from leadagent.agent.session import CallSession
from leadagent.compliance import check_call_allowed, resolve_timezone
from leadagent.config import Settings, get_settings
from leadagent.events import EventBus, serialize_event
from leadagent.integrations import Integrations
from leadagent.integrations.base import IntegrationError
from leadagent.postcall import process_call
from leadagent.seed import seed

STATIC = Path(__file__).parent / "static"


class State:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.integrations = Integrations.from_settings(settings)
        self.bus = EventBus()
        self.sessions: dict[str, CallSession] = {}  # live + pending calls
        self.tasks: set[asyncio.Task] = set()
        self.webrtc = None

    def spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t


class NewCall(BaseModel):
    lead_id: int
    mode: str = "browser"  # browser | phone | simulated


class NewLead(BaseModel):
    name: str
    phone: str
    email: str = ""
    address: str = ""
    state: str = ""
    timezone: str = ""
    consent: bool = True
    notes: str = ""


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.init_db(settings.db_path)
        seed(settings)
        settings.recordings_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"integrations: {app.state.s.integrations.modes()} | voice ready: {settings.voice_ready}")
        yield

    app = FastAPI(title="SunPeak voice agent", lifespan=lifespan)
    app.state.s = state = State(settings)

    # ------------------------------------------------------------------ status
    @app.get("/api/status")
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
            "phone_ready": state.integrations.telephony.mode == "live",
            "live_calls": list(state.sessions),
        }

    # ------------------------------------------------------------------- leads
    def lead_view(lead: db.Lead, dnc: set[str], now: datetime) -> dict[str, Any]:
        result = check_call_allowed(lead, now, dnc, (settings.calling_window_start, settings.calling_window_end))
        tz = resolve_timezone(lead)
        return {
            **lead.model_dump(mode="json"),
            "local_time": now.astimezone(tz).strftime("%-I:%M %p") if tz else None,
            "callable": result.allowed,
            "compliance": result.as_dicts(),
        }

    @app.get("/api/leads")
    async def list_leads() -> list[dict[str, Any]]:
        now, dnc = datetime.now(UTC), db.dnc_phones()
        with db.session_scope() as s:
            return [lead_view(lead, dnc, now) for lead in s.exec(select(db.Lead))]

    @app.post("/api/leads")
    async def create_lead(body: NewLead) -> dict[str, Any]:
        with db.session_scope() as s:
            lead = db.Lead(**body.model_dump())
            s.add(lead)
            s.commit()
            s.refresh(lead)
        return lead_view(lead, db.dnc_phones(), datetime.now(UTC))

    @app.get("/api/dnc")
    async def list_dnc() -> list[dict[str, Any]]:
        with db.session_scope() as s:
            return [e.model_dump(mode="json") for e in s.exec(select(db.DncEntry))]

    # ------------------------------------------------------------------- calls
    @app.get("/api/calls")
    async def list_calls() -> list[dict[str, Any]]:
        with db.session_scope() as s:
            calls = s.exec(select(db.Call).order_by(col(db.Call.created_at).desc()).limit(50)).all()
            leads = {lead.id: lead.name for lead in s.exec(select(db.Lead))}
        return [{**c.model_dump(mode="json"), "lead_name": leads.get(c.lead_id, "?")} for c in calls]

    @app.get("/api/calls/{call_id}")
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

    @app.post("/api/calls")
    async def start_call(body: NewCall) -> dict[str, Any]:
        lead = db.get_lead(body.lead_id)
        if lead is None:
            raise HTTPException(404, "lead not found")
        if body.mode not in ("browser", "phone", "simulated"):
            raise HTTPException(422, "mode must be 'browser', 'phone' or 'simulated'")

        result = check_call_allowed(
            lead, datetime.now(UTC), db.dnc_phones(), (settings.calling_window_start, settings.calling_window_end)
        )
        with db.session_scope() as s:
            call = db.Call(lead_id=lead.id, mode=body.mode, compliance=result.as_dicts())
            s.add(call)
            s.commit()
            s.refresh(call)
        await state.bus.publish(call.id, "compliance_check", {"allowed": result.allowed, "checks": result.as_dicts()})

        if not result.allowed:
            db.update_call(call.id, status=db.CallStatus.BLOCKED, block_reason=result.reason)
            await state.bus.publish(call.id, "call_blocked", {"reason": result.reason})
            return {"call_id": call.id, "status": "blocked", "reason": result.reason}

        if body.mode != "simulated" and not settings.voice_ready:
            reason = "voice keys missing: set ANTHROPIC_API_KEY, DEEPGRAM_API_KEY and CARTESIA_API_KEY"
            db.update_call(call.id, status=db.CallStatus.FAILED, block_reason=reason)
            await state.bus.publish(call.id, "call_failed", {"reason": reason})
            return {"call_id": call.id, "status": "failed", "reason": reason}

        session = CallSession(call_id=call.id, lead=lead, settings=settings, integrations=state.integrations,
                              bus=state.bus, mode=body.mode)

        # Pre-dial CRM lookup: is this lead already known?
        try:
            rec = await state.integrations.crm.lookup(lead.email, lead.phone)
            await session.emit("crm_lookup", found=rec is not None, status=rec.status if rec else "new lead",
                               mode=state.integrations.crm.mode)
        except IntegrationError as e:
            await session.emit("crm_lookup", found=False, error=str(e))

        state.sessions[call.id] = session
        if body.mode == "simulated":
            state.spawn(run_session(session, None, telephony=False))
        elif body.mode == "phone":
            try:
                sid = await state.integrations.telephony.place_call(lead.phone, call.id)
            except IntegrationError as e:
                state.sessions.pop(call.id, None)
                db.update_call(call.id, status=db.CallStatus.FAILED, block_reason=str(e))
                await session.emit("call_failed", reason=str(e))
                return {"call_id": call.id, "status": "failed", "reason": str(e)}
            session.twilio_sid = sid
            db.update_call(call.id, twilio_sid=sid)
            await session.emit("dialing", to=lead.phone, twilio_sid=sid)
        return {"call_id": call.id, "status": "dialing"}

    @app.post("/api/calls/{call_id}/hangup")
    async def hangup(call_id: str) -> dict[str, str]:
        session = state.sessions.get(call_id)
        if session is None or session.end_call is None:
            raise HTTPException(404, "no live call with that id")
        await session.end_call(reason="dashboard")
        return {"status": "ending"}

    @app.post("/api/calls/{call_id}/retry")
    async def retry(call_id: str) -> dict[str, Any]:
        if db.get_call(call_id) is None:
            raise HTTPException(404, "call not found")
        return await process_call(call_id, settings, state.integrations, state.bus)

    async def run_session(session: CallSession, transport, telephony: bool) -> None:
        db.update_call(session.call_id, status=db.CallStatus.IN_PROGRESS, started_at=datetime.now(UTC))
        recording = None
        try:
            if transport is None:  # dry run: scripted conversation, real tools + delivery
                from leadagent.simulate import run_dry_run

                await run_dry_run(session)
            else:
                from leadagent.agent.bot import run_call

                recording = await run_call(transport, session, telephony=telephony)
        finally:
            state.sessions.pop(session.call_id, None)
            db.update_call(
                session.call_id,
                ended_at=datetime.now(UTC),
                transcript=session.transcript,
                facts=session.facts,
                disposition=session.disposition or ("no_conversation" if not session.transcript else "incomplete"),
                recording_path=str(recording) if recording else "",
            )
            await session.emit("call_ended", disposition=session.disposition, turns=len(session.transcript))
        await process_call(session.call_id, settings, state.integrations, state.bus)

    # --------------------------------------------------- browser (WebRTC) calls
    @app.post("/api/offer")
    async def webrtc_offer(call_id: str, request: dict[str, Any]) -> dict[str, Any]:
        from pipecat.transports.base_transport import TransportParams
        from pipecat.transports.smallwebrtc.request_handler import SmallWebRTCRequest, SmallWebRTCRequestHandler
        from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

        session = state.sessions.get(call_id)
        if session is None or session.mode != "browser":
            raise HTTPException(404, "no pending browser call with that id")
        if state.webrtc is None:
            state.webrtc = SmallWebRTCRequestHandler()

        async def on_connection(connection) -> None:
            transport = SmallWebRTCTransport(
                webrtc_connection=connection,
                params=TransportParams(audio_in_enabled=True, audio_out_enabled=True),
            )
            state.spawn(run_session(session, transport, telephony=False))

        answer = await state.webrtc.handle_web_request(SmallWebRTCRequest.from_dict(request), on_connection)
        return answer or {}

    # ------------------------------------------------------ Twilio phone calls
    @app.websocket("/ws/twilio")
    async def twilio_stream(websocket: WebSocket) -> None:
        from pipecat.runner.utils import parse_telephony_websocket
        from pipecat.serializers.twilio import TwilioFrameSerializer
        from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport

        await websocket.accept()
        _, call_data = await parse_telephony_websocket(websocket)
        call_id = (call_data.get("body") or {}).get("call_id", "")
        session = state.sessions.get(call_id)
        if session is None:
            logger.warning(f"twilio stream for unknown call {call_id!r}")
            await websocket.close()
            return
        transport = FastAPIWebsocketTransport(
            websocket=websocket,
            params=FastAPIWebsocketParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                add_wav_header=False,
                serializer=TwilioFrameSerializer(
                    stream_sid=call_data["stream_id"],
                    call_sid=call_data["call_id"],
                    account_sid=settings.twilio_account_sid,
                    auth_token=settings.twilio_auth_token,
                ),
            ),
        )
        await run_session(session, transport, telephony=True)

    @app.post("/twilio/status/{call_id}")
    async def twilio_status(call_id: str, CallStatus: str = Form(""), CallDuration: str = Form("")) -> dict:
        await state.bus.publish(call_id, "twilio_status", {"status": CallStatus, "duration": CallDuration})
        call = db.get_call(call_id)
        if call and CallStatus in ("busy", "no-answer", "failed", "canceled") and call.started_at is None:
            state.sessions.pop(call_id, None)
            db.update_call(call_id, status=db.CallStatus.FAILED, block_reason=f"twilio: {CallStatus}",
                           disposition="no_conversation")
            state.spawn(process_call(call_id, settings, state.integrations, state.bus))
        return {"ok": True}

    # ------------------------------------------------------- dashboard events
    @app.websocket("/ws/events")
    async def events_ws(websocket: WebSocket) -> None:
        await websocket.accept()
        q = state.bus.subscribe()
        try:
            while True:
                await websocket.send_json(await q.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            state.bus.unsubscribe(q)

    @app.get("/recordings/{call_id}.wav")
    async def recording(call_id: str) -> FileResponse:
        call = db.get_call(call_id)
        if call is None or not call.recording_path or not Path(call.recording_path).exists():
            raise HTTPException(404, "no recording")
        return FileResponse(call.recording_path, media_type="audio/wav", filename=f"{call_id}.wav")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def main() -> None:
    import uvicorn

    uvicorn.run(create_app(), host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
