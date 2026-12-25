"""Session check in front of the console API.

The console is reachable on the public domain and manages secrets, so every
route under ``CONSOLE_API_PREFIX`` except the login itself requires a valid
session cookie.

* The cookie is ``HttpOnly`` + ``Secure`` + ``SameSite=Strict``, scoped to
  ``/console``.
* State-changing requests must also carry ``CSRF_HEADER``: a cross-site form
  cannot set a custom header, so this holds even where ``SameSite`` is not
  enforced.
* The validated ``Session`` is left on the request under
  ``SESSION_REQUEST_KEY``. A handler takes the signed-in user from there.
"""

import asyncio
import logging
import time

from aiohttp import web

from ..api import CONSOLE_API_PREFIX, Handler, error_response
from .sessions import check_session

log = logging.getLogger("console.auth.middleware")

LOGIN_PATH = f"{CONSOLE_API_PREFIX}/session"

SESSION_COOKIE = "relayport_console_session"

CSRF_HEADER = "X-RelayPort-Console"

# Request key under which the middleware leaves the validated session.
SESSION_REQUEST_KEY = "console_session"

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@web.middleware
async def console_auth_middleware(
    request: web.Request,
    handler: Handler,
) -> web.StreamResponse:
    """Require a valid session on every route under ``CONSOLE_API_PREFIX``."""
    if not request.path.startswith(f"{CONSOLE_API_PREFIX}/"):
        return await handler(request)

    if request.method not in _SAFE_METHODS and CSRF_HEADER not in request.headers:
        return error_response(403, f"Missing {CSRF_HEADER} header")

    if request.method == "POST" and request.path == LOGIN_PATH:
        return await handler(request)

    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return error_response(401, "Not signed in")

    try:
        # Read on every request, so a session stops working as soon as its
        # row or its user is deleted.
        session = await asyncio.to_thread(check_session, token, now=int(time.time()))
    except Exception:
        log.exception("Console session check failed")
        return error_response(500, "Internal server error")
    if session is None:
        return error_response(401, "Not signed in")

    request[SESSION_REQUEST_KEY] = session
    return await handler(request)
