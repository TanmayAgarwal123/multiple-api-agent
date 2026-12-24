"""Shared plumbing for third-party integrations."""

from __future__ import annotations

from typing import Any

import httpx

DEFAULT_TIMEOUT = httpx.Timeout(6.0, connect=3.0)
# Generic client name: never send user-identifying details to third parties.
USER_AGENT = "leadagent-demo/0.1"
NOTHING_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class IntegrationError(Exception):
    """A third-party call failed. Message is safe to show in the dashboard."""

    def __init__(self, service: str, message: str):
        super().__init__(f"{service}: {message}")
        self.service = service


def client(**kw: Any) -> httpx.AsyncClient:
    headers = {"User-Agent": USER_AGENT, **kw.pop("headers", {})}
    return httpx.AsyncClient(timeout=kw.pop("timeout", DEFAULT_TIMEOUT), headers=headers, **kw)


async def request_json(
    service: str,
    method: str,
    url: str,
    *,
    retries: int = 1,
    idempotent: bool | None = None,
    headers: dict[str, str] | None = None,
    **kw: Any,
) -> Any:
    """HTTP request with a timeout, repeated only when that cannot do the work twice.

    Connection failures are always retried, because nothing was sent. Timeouts and 5xx answers are
    retried only for idempotent requests: GET, or whatever the caller marks as such.
    """
    if idempotent is None:
        idempotent = method.upper() in ("GET", "HEAD")
    attempt = 0
    while True:
        try:
            async with client(headers=headers or {}) as c:
                resp = await c.request(method, url, **kw)
        except httpx.HTTPError as e:
            error = IntegrationError(service, f"{type(e).__name__}: {e}")
            repeatable = idempotent or isinstance(e, NOTHING_SENT)
        else:
            if resp.status_code < 400:
                return resp.json() if resp.content else {}
            if resp.status_code < 500:
                raise IntegrationError(service, f"HTTP {resp.status_code}: {resp.text[:200]}")
            error, repeatable = IntegrationError(service, f"HTTP {resp.status_code}"), idempotent
        if not repeatable or attempt >= retries:
            raise error
        attempt += 1
