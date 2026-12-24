"""Recording delivery: email (Resend) and Slack (incoming webhook), or file-outbox mocks."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from leadagent.integrations.base import IntegrationError, client, request_json


class ResendEmail:
    mode = "live"

    def __init__(self, api_key: str, sender: str):
        self.api_key, self.sender = api_key, sender

    async def send(
        self, to: str, subject: str, html: str, attachment: Path | None, idempotency_key: str = ""
    ) -> str:
        body: dict[str, Any] = {"from": self.sender, "to": [to], "subject": subject, "html": html}
        if attachment and attachment.exists():
            body["attachments"] = [
                {"filename": attachment.name, "content": base64.b64encode(attachment.read_bytes()).decode()}
            ]
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key  # Resend sends one email per key
        return (await request_json("resend", "POST", "https://api.resend.com/emails", headers=headers, json=body,
                                   idempotent=bool(idempotency_key))).get("id", "")


class SlackWebhook:
    mode = "live"

    def __init__(self, url: str):
        self.url = url

    async def send(self, text: str, blocks: list[dict[str, Any]]) -> str:
        # Slack webhooks answer with plain-text "ok", not JSON.
        async with client() as c:
            resp = await c.post(self.url, json={"text": text, "blocks": blocks})
        if resp.status_code != 200:
            raise IntegrationError("slack", f"HTTP {resp.status_code}: {resp.text[:200]}")
        return "ok"


class OutboxEmail:
    """Writes the email (with attachment path) to data/outbox/ instead of sending."""

    mode = "mock"

    def __init__(self, outbox: Path):
        self.outbox = outbox

    async def send(
        self, to: str, subject: str, html: str, attachment: Path | None, idempotency_key: str = ""
    ) -> str:
        self.outbox.mkdir(parents=True, exist_ok=True)
        # Named after the key: a repeated send replaces the file, as Resend ignores a repeated key.
        msg_id = f"email-{idempotency_key.removesuffix('-email') or uuid.uuid4().hex[:8]}"
        (self.outbox / f"{msg_id}.html").write_text(
            f"<!-- to: {to} | subject: {subject} | attachment: {attachment} | "
            f"{datetime.now(UTC).isoformat()} -->\n{html}"
        )
        return msg_id


class OutboxSlack:
    mode = "mock"

    def __init__(self, outbox: Path):
        self.outbox = outbox

    async def send(self, text: str, blocks: list[dict[str, Any]]) -> str:
        self.outbox.mkdir(parents=True, exist_ok=True)
        msg_id = f"slack-{uuid.uuid4().hex[:8]}"
        (self.outbox / f"{msg_id}.json").write_text(json.dumps({"text": text, "blocks": blocks}, indent=2))
        return msg_id
