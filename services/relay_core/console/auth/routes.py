"""Console API — session endpoints.

    POST   /session — log in (sign-in name and password)
    GET    /session — current session
    DELETE /session — log out
"""

import asyncio
import logging
import time

from aiohttp import web

from ..api import (
    CONSOLE_PREFIX,
    ApiError,
    json_errors,
    json_response,
    parse_model,
    read_json,
    to_iso,
)
from ..models import LoginRequest, SessionResponse
from ..state import CONSOLE_STATE_KEY
from .middleware import LOGIN_PATH, SESSION_COOKIE, SESSION_REQUEST_KEY
from .sessions import Session, end_session, sign_in
from .settings import get_session_ttl_s
from .sign_in_limits import PasswordCheckQueueFullError, client_key

log = logging.getLogger("console.auth.routes")

# Retry-After sent when the password check queue is full: it drains in
# well under a second per check.
_PASSWORD_CHECK_QUEUE_RETRY_AFTER_S = 5


def _session_response(session: Session) -> SessionResponse:
    return SessionResponse(
        authenticated=True, userId=session.user_id, expiresAt=to_iso(session.expires_at),
    )


@json_errors
async def handle_login(request: web.Request) -> web.StreamResponse:
    """POST /session — exchange a sign-in name and password for a session cookie."""
    state = request.app[CONSOLE_STATE_KEY]
    now = time.time()
    client = client_key(request)

    # Counted before the password is even read: check-and-record is one
    # call, so parallel guesses cannot outrun the limit. Every sign-in first,
    # so that one refused by that limit is not counted as a failed one.
    wait_s = (
        state.sign_in_limit.register_attempt(client, now)
        or state.login_limit.register_attempt(client, now)
    )
    if wait_s:
        log.warning("Console login throttled")
        raise ApiError(
            429, "Too many login attempts — try again later",
            headers={"Retry-After": str(wait_s)},
        )

    body = parse_model(LoginRequest, await read_json(request))
    ttl_s = get_session_ttl_s()
    try:
        session = await state.password_checks.run(
            client, sign_in, body.signInName, body.password, ttl_s=ttl_s, now=int(now),
        )
    except PasswordCheckQueueFullError:
        log.warning("Console login refused — too many password checks in progress")
        raise ApiError(
            429, "Too many login attempts — try again later",
            headers={"Retry-After": str(_PASSWORD_CHECK_QUEUE_RETRY_AFTER_S)},
        ) from None
    if session is None:
        # One message for an unknown name and a wrong password. The name is
        # not logged: it can be an email address.
        log.warning("Console login failed")
        raise ApiError(401, "Invalid user name or password")

    # The failed attempts only: the count of all sign-ins stays.
    state.login_limit.reset(client)
    log.info("Console login succeeded")

    response = json_response(_session_response(session))
    response.set_cookie(
        SESSION_COOKIE,
        session.token,
        max_age=ttl_s,
        path=CONSOLE_PREFIX,
        secure=True,
        httponly=True,
        samesite="Strict",
    )
    return response


@json_errors
async def handle_session(request: web.Request) -> web.StreamResponse:
    """GET /session — confirm the session is valid and when it expires."""
    session: Session = request[SESSION_REQUEST_KEY]
    return json_response(_session_response(session))


@json_errors
async def handle_logout(request: web.Request) -> web.StreamResponse:
    """DELETE /session — end the session and clear the cookie."""
    session: Session = request[SESSION_REQUEST_KEY]
    await asyncio.to_thread(end_session, session.token)
    response = web.Response(status=204)
    response.del_cookie(
        SESSION_COOKIE,
        path=CONSOLE_PREFIX,
        secure=True,
        httponly=True,
        samesite="Strict",
    )
    return response


def register_session_routes(router: web.UrlDispatcher) -> None:
    router.add_post(LOGIN_PATH, handle_login)
    router.add_get(LOGIN_PATH, handle_session)
    router.add_delete(LOGIN_PATH, handle_logout)
