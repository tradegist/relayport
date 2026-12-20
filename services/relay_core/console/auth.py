"""Web console auth — password login, server-side sessions, middleware.

The console is reachable on the public domain and manages secrets, so every
route under ``CONSOLE_API_PREFIX`` except the login itself requires a valid
session cookie.

* The operator logs in with ``CONSOLE_PASSWORD``; the server issues a random
  session token and stores only its SHA-256 hash.
* The cookie is ``HttpOnly`` + ``Secure`` + ``SameSite=Strict``, scoped to
  ``/console``. State-changing requests must also carry ``CSRF_HEADER``: a
  cross-site form cannot set a custom header, so this holds even where
  ``SameSite`` is not enforced.
* A session records a fingerprint of the password it was issued under, so
  changing ``CONSOLE_PASSWORD`` invalidates every existing session.
* Login attempts are throttled per client.
"""

import asyncio
import hashlib
import hmac
import logging
import math
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from aiohttp import web

from .models import ConsoleErrorResponse
from .settings import get_console_password
from .store import (
    connect,
    delete_expired_sessions,
    delete_session,
    get_session,
    insert_session,
)

log = logging.getLogger("console.auth")

_Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

CONSOLE_PREFIX = "/console"
# Every console API route is registered under this prefix, and the middleware
# uses the same constant to decide what needs a session — never hardcode it.
CONSOLE_API_PREFIX = f"{CONSOLE_PREFIX}/api"
LOGIN_PATH = f"{CONSOLE_API_PREFIX}/session"

SESSION_COOKIE = "relayport_console_session"
CSRF_HEADER = "X-RelayPort-Console"
# Request key under which the middleware leaves the validated session.
SESSION_REQUEST_KEY = "console_session"

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_FINGERPRINT_CONTEXT = b"relayport-console-session-v1"

MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_S = 15 * 60
# Upper bound on tracked clients, so a flood of distinct addresses cannot
# grow the throttle without limit.
_MAX_TRACKED_CLIENTS = 4096


@dataclass(frozen=True, slots=True)
class Session:
    token: str
    expires_at: int


def error_response(
    status: int,
    message: str,
    *,
    fields: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> web.Response:
    """Build the structured JSON body every non-2xx console response uses."""
    body = ConsoleErrorResponse(error=message, fields=fields)
    return web.json_response(
        body.model_dump(exclude_none=True), status=status, headers=headers,
    )


# ── Password and tokens ──────────────────────────────────────────────


def verify_password(candidate: str, configured: str) -> bool:
    """Constant-time password comparison.

    An empty configured password never matches: ``compare_digest("", "")``
    is True, which would turn a missing ``CONSOLE_PASSWORD`` into no auth.
    """
    if not configured:
        return False
    return hmac.compare_digest(candidate.encode(), configured.encode())


def password_fingerprint(password: str) -> str:
    """Keyed digest binding a session to the password it was issued under."""
    return hmac.new(
        password.encode(), _FINGERPRINT_CONTEXT, hashlib.sha256,
    ).hexdigest()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ── Sessions (blocking — each opens its own connection; call via to_thread) ──


def create_session(
    password: str, *, ttl_s: int, now: int, db_path: str | None = None,
) -> Session:
    """Issue a session and persist its hash. Also prunes expired sessions."""
    token = secrets.token_urlsafe(32)
    expires_at = now + ttl_s
    with connect(db_path) as conn:
        delete_expired_sessions(conn, now)
        insert_session(
            conn,
            token_hash=_hash_token(token),
            password_fp=password_fingerprint(password),
            created_at=now,
            expires_at=expires_at,
        )
    return Session(token=token, expires_at=expires_at)


def check_session(
    token: str, password: str, *, now: int, db_path: str | None = None,
) -> int | None:
    """Return the session's expiry (epoch seconds), or None if it is not valid.

    Not valid means: unknown token, expired, or issued under a different
    ``CONSOLE_PASSWORD``.
    """
    with connect(db_path) as conn:
        row = get_session(conn, _hash_token(token))
    if row is None or row.expires_at <= now:
        return None
    if not hmac.compare_digest(row.password_fp, password_fingerprint(password)):
        return None
    return row.expires_at


def end_session(token: str, db_path: str | None = None) -> None:
    with connect(db_path) as conn:
        delete_session(conn, _hash_token(token))


# ── Login throttle ───────────────────────────────────────────────────


class LoginThrottle:
    """Per-client sliding-window limit on login attempts.

    In-memory, so a relay restart clears it. Only ever touched from the
    event-loop thread, and ``register_attempt`` checks and records in one
    call with no ``await`` in between — concurrent logins cannot all slip
    past the limit before any of them is counted.
    """

    def __init__(
        self,
        max_attempts: int = MAX_LOGIN_ATTEMPTS,
        window_s: float = LOGIN_WINDOW_S,
    ) -> None:
        self._max_attempts = max_attempts
        self._window_s = window_s
        self._attempts: dict[str, deque[float]] = {}

    def _prune(self, client: str, now: float) -> deque[float]:
        attempts = self._attempts.get(client)
        if attempts is None:
            return deque()
        while attempts and attempts[0] <= now - self._window_s:
            attempts.popleft()
        if not attempts:
            del self._attempts[client]
        return attempts

    def _prune_all(self, now: float) -> None:
        for client in list(self._attempts):
            self._prune(client, now)

    def register_attempt(self, client: str, now: float) -> int:
        """Count one login attempt.

        Returns 0 when the attempt may proceed, otherwise the number of
        seconds the client must wait. A successful login should call
        ``reset()`` so only failures add up.
        """
        attempts = self._prune(client, now)
        if len(attempts) >= self._max_attempts:
            return max(1, math.ceil(attempts[0] + self._window_s - now))
        if not attempts:
            if len(self._attempts) >= _MAX_TRACKED_CLIENTS:
                self._prune_all(now)
            if len(self._attempts) >= _MAX_TRACKED_CLIENTS:
                # Fail closed: refuse clients we cannot track.
                return math.ceil(self._window_s)
            attempts = self._attempts.setdefault(client, deque())
        attempts.append(now)
        return 0

    def reset(self, client: str) -> None:
        self._attempts.pop(client, None)


def client_key(request: web.Request) -> str:
    """Identify the caller for throttling. Never log the returned value.

    Behind Caddy the peer is always the proxy, so the first
    ``X-Forwarded-For`` hop is used — Caddy overwrites that header with the
    real client address unless ``trusted_proxies`` is configured. The relay
    port is not published in production, so a client cannot reach it
    directly to forge the header.
    """
    forwarded = request.headers.get("X-Forwarded-For", "")
    first_hop = forwarded.split(",", 1)[0].strip()
    return first_hop or request.remote or "unknown"


# ── Middleware ───────────────────────────────────────────────────────


@web.middleware
async def console_auth_middleware(
    request: web.Request,
    handler: _Handler,
) -> web.StreamResponse:
    """Require a valid session on every route under ``CONSOLE_API_PREFIX``."""
    if not request.path.startswith(f"{CONSOLE_API_PREFIX}/"):
        return await handler(request)

    if request.method not in _SAFE_METHODS and CSRF_HEADER not in request.headers:
        return error_response(403, f"Missing {CSRF_HEADER} header")

    if request.method == "POST" and request.path == LOGIN_PATH:
        return await handler(request)

    try:
        # Raises on an empty or too-short password, so a missing
        # CONSOLE_PASSWORD can never reach a comparison.
        password = get_console_password()
    except SystemExit as exc:
        log.error("Console auth is misconfigured — rejecting request: %s", exc)
        return error_response(500, "Server misconfigured")

    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return error_response(401, "Not signed in")

    try:
        expires_at = await asyncio.to_thread(
            check_session, token, password, now=int(time.time()),
        )
    except Exception:
        log.exception("Console session check failed")
        return error_response(500, "Internal server error")
    if expires_at is None:
        return error_response(401, "Not signed in")

    request[SESSION_REQUEST_KEY] = Session(token=token, expires_at=expires_at)
    return await handler(request)
