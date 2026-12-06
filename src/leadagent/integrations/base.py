"""Shared plumbing for third-party integrations."""

from __future__ import annotations

from typing import Any

import httpx

DEFAULT_TIMEOUT = httpx.Timeout(6.0, connect=3.0)
# Generic client name: never send user-identifying details to third parties.
USER_AGENT = "leadagent-demo/0.1"


class IntegrationError(Exception):
    """A third-party call failed. Message is safe to show in the dashboard."""

    def __init__(self, service: str, message: str):
        super().__init__(f"{service}: {message}")
        self.service = service


def client(**kw: Any) -> httpx.AsyncClient:
    headers = {"User-Agent": USER_AGENT, **kw.pop("headers", {})}
    return httpx.AsyncClient(timeout=kw.pop("timeout", DEFAULT_TIMEOUT), headers=headers, **kw)


async def request_json(
    service: str, method: str, url: str, *, retries: int = 1, **kw: Any
) -> Any:
    """HTTP request with timeout and one retry on network errors / 5xx."""
    last: Exception | None = None
    for _ in range(retries + 1):
        try:
            async with client(headers=kw.pop("headers", {})) as c:
                resp = await c.request(method, url, **kw)
            if resp.status_code >= 500:
                last = IntegrationError(service, f"HTTP {resp.status_code}")
                continue
            if resp.status_code >= 400:
                raise IntegrationError(service, f"HTTP {resp.status_code}: {resp.text[:200]}")
            return resp.json() if resp.content else {}
        except httpx.HTTPError as e:
            last = IntegrationError(service, f"{type(e).__name__}: {e}")
    assert last is not None
    raise last
