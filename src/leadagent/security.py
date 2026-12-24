"""Who may call what: operator auth, Twilio signatures and signed recording links.

Every key is derived from the operator token, so changing API_TOKEN ends all sessions and links.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from collections import deque
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from fastapi import HTTPException
from loguru import logger
from starlette.requests import HTTPConnection, Request
from twilio.request_validator import RequestValidator

from leadagent.config import Settings
from leadagent.db import Clock, utcnow

SESSION_COOKIE = "leadagent_session"
SESSION_TTL_S = 7 * 24 * 3600
MIN_TOKEN_LENGTH = 24  # bearer tokens are not rate limited, so one must be too long to guess
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def ensure_api_token(settings: Settings) -> str:
    """The operator token. A blank API_TOKEN is replaced by one kept in a file only its owner can read.

    Raises ValueError if the configured token is too short.
    """
    if settings.api_token:
        if len(settings.api_token) < MIN_TOKEN_LENGTH:
            raise ValueError(f"API_TOKEN must have at least {MIN_TOKEN_LENGTH} characters. Leave it blank to have one "
                             "generated, or use: openssl rand -hex 32")
        return settings.api_token
    path = settings.api_token_path
    path.parent.mkdir(parents=True, exist_ok=True)
    token = path.read_text().strip() if path.exists() else ""
    if token:
        path.chmod(0o600)
    else:
        path.unlink(missing_ok=True)
        token = secrets.token_urlsafe(32)
        # O_EXCL with the mode set at creation: the token is never readable by others, not even briefly.
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(token + "\n")
    settings.api_token = token
    return token


def _sign(settings: Settings, purpose: str, *parts: object) -> str:
    message = "\n".join([purpose, *map(str, parts)])
    return hmac.new(ensure_api_token(settings).encode(), message.encode(), hashlib.sha256).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())  # bytes: str arguments must be ASCII


def _signature_ok(settings: Settings, given: str, now: datetime, purpose: str, *parts: object) -> bool:
    """Check a signature whose last part is a Unix expiry time."""
    exp = str(parts[-1])
    signed = _same(given, _sign(settings, purpose, *parts))
    return signed and exp.isascii() and exp.isdigit() and int(exp) > now.timestamp()


# ---------------------------------------------------------------- operator


def is_operator(conn: HTTPConnection) -> bool:
    state = conn.app.state.s
    token = state.settings.api_token
    if not token:
        return False
    scheme, _, given = conn.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and _same(given.strip(), token):
        return True
    exp, _, sig = conn.cookies.get(SESSION_COOKIE, "").partition(".")
    return _signature_ok(state.settings, sig, state.clock(), "session", exp)


async def require_operator(request: HTTPConnection) -> None:
    """FastAPI dependency: 401 unless the caller has the bearer token or a login cookie."""
    if not is_operator(request):
        raise HTTPException(401, "operator token required")


def session_cookie(settings: Settings, now: datetime) -> str:
    """A signed expiry time. It does not contain the token."""
    exp = int(now.timestamp()) + SESSION_TTL_S
    return f"{exp}.{_sign(settings, 'session', exp)}"


class LoginLimiter:
    """At most 10 failed logins a minute in total: behind a tunnel every client has the same address."""

    def __init__(self, clock: Clock, max_failures: int = 10, window: timedelta = timedelta(minutes=1)) -> None:
        self.clock, self.max_failures, self.window = clock, max_failures, window
        self.failures: deque[datetime] = deque()

    def check(self, settings: Settings, token: str) -> None:
        """Raises 429 when limited and 401 for a wrong token."""
        now = self.clock()
        while self.failures and self.failures[0] <= now - self.window:
            self.failures.popleft()
        if len(self.failures) >= self.max_failures:
            raise HTTPException(429, "too many failed logins; wait a minute")
        if not settings.api_token or not _same(token, settings.api_token):
            self.failures.append(now)
            raise HTTPException(401, "wrong token")


def origin_allowed(settings: Settings, origin: str | None) -> bool:
    """Browsers always send Origin on a websocket; other clients may omit it."""
    if origin is None:
        return True
    try:
        given, public = urlsplit(origin), urlsplit(settings.public_base_url)
        return given.hostname in LOCAL_HOSTS or (
            (given.scheme, given.hostname, given.port) == (public.scheme, public.hostname, public.port)
        )
    except ValueError:  # malformed port
        return False


# ------------------------------------------------------------------ Twilio


async def require_twilio(request: Request) -> dict[str, str]:
    """FastAPI dependency: the form fields of a request Twilio signed, else 403.

    Twilio signs the public URL it was given. request.url is the address behind the proxy, so it is not used.
    """
    settings: Settings = request.app.state.s.settings
    signature = request.headers.get("x-twilio-signature", "")
    if settings.must_validate_twilio and not (signature and settings.twilio_auth_token):
        raise HTTPException(403, "not a signed Twilio request")
    form = await request.form()
    if settings.must_validate_twilio:
        url = settings.public_base_url + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if not RequestValidator(settings.twilio_auth_token).validate(url, form, signature):
            logger.warning(f"rejected a request to {request.url.path}: bad Twilio signature")
            raise HTTPException(403, "bad Twilio signature")
    return {k: v for k, v in form.items() if isinstance(v, str)}


# -------------------------------------------------------------- recordings


def signed_recording_url(
    settings: Settings, call_id: str, ttl_s: int = 7 * 24 * 3600, *, now: datetime | None = None
) -> str:
    """Absolute link to a recording that works without operator auth until it expires."""
    exp = int((now or utcnow()).timestamp()) + ttl_s
    sig = _sign(settings, "recording", call_id, exp)
    return f"{settings.public_base_url}/recordings/{call_id}.wav?exp={exp}&sig={sig}"


def recording_link_ok(settings: Settings, call_id: str, exp: str, sig: str, now: datetime) -> bool:
    return _signature_ok(settings, sig, now, "recording", call_id, exp)
