"""Bolna: the real POST /call of its self-hosted Twilio server, with the Twilio client replaced."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.update(TWILIO_ACCOUNT_SID="ACtest", TWILIO_AUTH_TOKEN="x", TWILIO_PHONE_NUMBER="+15005550006",
                  LOCAL_SETUP_API_KEY="k")
sys.path[:0] = [sys.argv[2], sys.argv[2] + "/telephony_server"]
import twilio_api_server as server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

dials = []
server.twilio_client = SimpleNamespace(calls=SimpleNamespace(create=lambda **kw: dials.append(kw["to"])))
server.populate_ngrok_tunnels = lambda: ("https://example.com", "wss://example.com")
client = TestClient(server.app, headers={"Authorization": "Bearer k"})
out = {}
for case in json.loads(Path(sys.argv[1]).read_text())["scenarios"]:
    dials.clear()
    r = client.post("/call", json={"agent_id": "a", "recipient_phone_number": case["phone"]})
    out[case["id"]] = {"dialed": bool(dials), "reason": "" if dials else f"HTTP {r.status_code}"}
print("RESULT" + json.dumps(out))
