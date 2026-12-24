"""Vocode: the real OutboundCall.start(), with Twilio's HTTP API replaced."""

import asyncio
import json
import sys
from pathlib import Path

from vocode.streaming.models.agent import ChatGPTAgentConfig
from vocode.streaming.models.telephony import TwilioConfig
from vocode.streaming.telephony.client import twilio_client
from vocode.streaming.telephony.config_manager.in_memory_config_manager import InMemoryConfigManager
from vocode.streaming.telephony.conversation.outbound_call import OutboundCall

dials = []


class Reply:
    ok, status = True, 201

    async def json(self):
        return {"sid": "CA_test"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class Session:
    def post(self, url, **kw):
        dials.append(kw["data"]["To"])
        return Reply()


class Requestor:
    def get_session(self):
        return Session()


twilio_client.AsyncRequestor = Requestor


async def main():
    out = {}
    for case in json.loads(Path(sys.argv[1]).read_text())["scenarios"]:
        dials.clear()
        call = OutboundCall(base_url="example.com", to_phone=case["phone"][1:], from_phone="15005550006",
                            config_manager=InMemoryConfigManager(),
                            agent_config=ChatGPTAgentConfig(prompt_preamble="x", openai_api_key="x"),
                            telephony_config=TwilioConfig(account_sid="ACtest", auth_token="x"),
                            transcriber_config=None, synthesizer_config=None)
        try:
            await call.start()
            error = ""
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        out[case["id"]] = {"dialed": bool(dials), "reason": error}
    return out


print("RESULT" + json.dumps(asyncio.run(main())))
