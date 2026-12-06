"""Outbound calling and warm transfer via Twilio Programmable Voice."""

from __future__ import annotations

import asyncio
from xml.sax.saxutils import quoteattr

from leadagent.integrations.base import IntegrationError


def stream_twiml(ws_url: str, call_id: str) -> str:
    """Connect the answered call's audio to our Pipecat websocket."""
    return (
        "<Response><Connect>"
        f"<Stream url={quoteattr(ws_url)}><Parameter name=\"call_id\" value={quoteattr(call_id)}/></Stream>"
        "</Connect></Response>"
    )


def transfer_twiml(number: str) -> str:
    return (
        "<Response><Say>Connecting you with a SunPeak energy advisor now.</Say>"
        f"<Dial>{number}</Dial></Response>"
    )


class TwilioTelephony:
    mode = "live"

    def __init__(self, account_sid: str, auth_token: str, from_number: str, base_url: str, ws_url: str):
        from twilio.rest import Client

        self._client = Client(account_sid, auth_token)
        self.from_number, self.base_url, self.ws_url = from_number, base_url, ws_url

    async def place_call(self, to: str, call_id: str) -> str:
        def _create() -> str:
            call = self._client.calls.create(
                to=to,
                from_=self.from_number,
                twiml=stream_twiml(f"{self.ws_url}/ws/twilio", call_id),
                status_callback=f"{self.base_url}/twilio/status/{call_id}",
                status_callback_event=["initiated", "ringing", "answered", "completed"],
                time_limit=600,
            )
            return call.sid

        try:
            return await asyncio.to_thread(_create)
        except Exception as e:  # twilio raises TwilioRestException / network errors
            raise IntegrationError("twilio", str(e)) from e

    async def transfer(self, call_sid: str, number: str) -> None:
        try:
            await asyncio.to_thread(lambda: self._client.calls(call_sid).update(twiml=transfer_twiml(number)))
        except Exception as e:
            raise IntegrationError("twilio", str(e)) from e


class MockTelephony:
    mode = "mock"

    async def place_call(self, to: str, call_id: str) -> str:
        raise IntegrationError(
            "twilio", "phone calls need TWILIO_* settings; use 'Talk in browser' instead"
        )

    async def transfer(self, call_sid: str, number: str) -> None:
        return None  # browser sessions: the dashboard shows the transfer event
