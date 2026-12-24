"""Outbound calling and warm transfer via Twilio Programmable Voice. Not exercised on a live call.

Warm transfer: <Dial> rings the closer, who hears a whisper (voice_api.py) and must press 1. Until then
the two are not connected, so a closer's voicemail cannot swallow the lead.
"""

from __future__ import annotations

import asyncio
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from leadagent.db import MAX_CALL_S
from leadagent.integrations.base import IntegrationError

CLOSER_RING_S = 20
CLOSER_KEYPRESS_S = 8
# "Not found" and "call is not in-progress": Twilio's answers for a call that has already ended.
ENDED_CALL_CODES = {20404, 21220}


def stream_twiml(ws_url: str, call_id: str, stream_token: str) -> str:
    """Connect the answered call's audio to our Pipecat websocket."""
    return (
        "<Response><Connect>"
        f"<Stream url={quoteattr(ws_url)}><Parameter name=\"call_id\" value={quoteattr(call_id)}/>"
        f"<Parameter name=\"stream_token\" value={quoteattr(stream_token)}/></Stream>"
        "</Connect></Response>"
    )


def transfer_twiml(number: str, call_id: str, base_url: str) -> str:
    """What the lead's call runs: announce, ring the closer, then ask voice_api how it went."""
    result_url, whisper_url = f"{base_url}/twilio/transfer/{call_id}", f"{base_url}/twilio/whisper/{call_id}"
    return (
        "<Response><Say>Connecting you with an energy advisor now.</Say>"
        f"<Dial timeout=\"{CLOSER_RING_S}\" action={quoteattr(result_url)}>"
        f"<Number url={quoteattr(whisper_url)}>{escape(number)}</Number></Dial></Response>"
    )


def whisper_twiml(text: str, accept_url: str) -> str:
    """What the closer hears. No key press hangs up on the closer, not on the lead."""
    return (
        f"<Response><Gather numDigits=\"1\" timeout=\"{CLOSER_KEYPRESS_S}\" action={quoteattr(accept_url)}>"
        f"<Say>{escape(text)} Press 1 to take the call.</Say></Gather><Hangup/></Response>"
    )


def say_and_hangup_twiml(text: str) -> str:
    return f"<Response><Say>{escape(text)}</Say><Hangup/></Response>"


class TwilioTelephony:
    mode = "live"

    def __init__(
        self,
        account_sid: str,
        auth_token: str,
        from_number: str,
        base_url: str,
        ws_url: str,
        *,
        wait_for_greeting: bool = False,
    ):
        """`wait_for_greeting`: report a machine only once its greeting is over, so a message can be left."""
        from twilio.rest import Client

        self._client = Client(account_sid, auth_token)
        self.from_number, self.base_url, self.ws_url = from_number, base_url, ws_url
        self.machine_detection = "DetectMessageEnd" if wait_for_greeting else "Enable"

    async def place_call(self, to: str, call_id: str, stream_token: str) -> str:
        def _create() -> str:
            call = self._client.calls.create(
                to=to,
                from_=self.from_number,
                twiml=stream_twiml(f"{self.ws_url}/ws/twilio", call_id, stream_token),
                status_callback=f"{self.base_url}/twilio/status/{call_id}",
                status_callback_event=["initiated", "ringing", "answered", "completed"],
                time_limit=MAX_CALL_S,
                # In the background, so a person who answers does not wait for the verdict.
                machine_detection=self.machine_detection,
                async_amd="true",
                async_amd_status_callback=f"{self.base_url}/twilio/amd/{call_id}",
                async_amd_status_callback_method="POST",
            )
            return call.sid

        try:
            return await asyncio.to_thread(_create)
        except Exception as e:  # twilio raises TwilioRestException / network errors
            raise IntegrationError("twilio", str(e)) from e

    async def _update(self, call_sid: str, **fields: str) -> None:
        try:
            await asyncio.to_thread(lambda: self._client.calls(call_sid).update(**fields))
        except Exception as e:
            raise IntegrationError("twilio", str(e)) from e

    async def transfer(self, call_sid: str, number: str, call_id: str) -> None:
        await self._update(call_sid, twiml=transfer_twiml(number, call_id, self.base_url))

    async def hangup(self, call_sid: str) -> None:
        """End the call. One that has already ended is not an error."""
        try:
            await self._update(call_sid, status="completed")
        except IntegrationError as e:
            if getattr(e.__cause__, "code", None) not in ENDED_CALL_CODES:
                raise

    async def leave_message(self, call_sid: str, text: str) -> None:
        """Speak fixed text, then hang up."""
        await self._update(call_sid, twiml=say_and_hangup_twiml(text))


class MockTelephony:
    mode = "mock"

    async def place_call(self, to: str, call_id: str, stream_token: str) -> str:
        raise IntegrationError(
            "twilio", "phone calls need TWILIO_* settings; use 'Talk in browser' instead"
        )

    async def transfer(self, call_sid: str, number: str, call_id: str) -> None:
        return None  # browser sessions: the dashboard shows the transfer event

    async def hangup(self, call_sid: str) -> None:
        return None

    async def leave_message(self, call_sid: str, text: str) -> None:
        return None


class RecordingMockTelephony:
    """For tests: a phone network that logs every request and returns fake SIDs."""

    mode = "recording"  # not "mock", so the app treats phone calls as available

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []  # {"op": method name, **arguments}, in order
        self.fail_with: Exception | None = None  # raised by every method while set, after logging

    def ops(self, op: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["op"] == op]

    def _log(self, op: str, **args: Any) -> None:
        self.calls.append({"op": op, **args})
        if self.fail_with:
            raise self.fail_with

    async def place_call(self, to: str, call_id: str, stream_token: str) -> str:
        self._log("place_call", to=to, call_id=call_id, stream_token=stream_token)
        return f"CA{len(self.ops('place_call')):032d}"

    async def hangup(self, call_sid: str) -> None:
        self._log("hangup", call_sid=call_sid)

    async def transfer(self, call_sid: str, number: str, call_id: str) -> None:
        self._log("transfer", call_sid=call_sid, number=number, call_id=call_id)

    async def leave_message(self, call_sid: str, text: str) -> None:
        self._log("leave_message", call_sid=call_sid, text=text)
