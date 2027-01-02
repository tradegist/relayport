"""Route middlewares — error handling and Bearer token auth."""

import hmac
import logging
import os
from collections.abc import Awaitable, Callable

from aiohttp import web

from market_data.errors import AppError, ErrorCode, UserError

log = logging.getLogger(__name__)

_Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

AUTH_PREFIX = "/v1/market-data"
_PUBLIC_PATHS = frozenset({f"{AUTH_PREFIX}/health"})


# Whoever sends a request chooses how long its path is.
_MAX_LOGGED_PATH_CHARS = 200


def _describe_path(request: web.Request) -> str:
    """Return the path of *request* for a log line: as it was sent, without its query, cut.

    Never decoded: a decoded path can hold a line break, and would then write
    a line of its own in the log.
    """
    path = request.raw_path.partition("?")[0]
    if len(path) <= _MAX_LOGGED_PATH_CHARS:
        return path
    return f"{path[:_MAX_LOGGED_PATH_CHARS]}… ({len(path)} characters)"


@web.middleware
async def error_middleware(request: web.Request, handler: _Handler) -> web.StreamResponse:
    """Catch AppError/UserError and unexpected exceptions; return structured JSON."""
    try:
        return await handler(request)
    except web.HTTPException as exc:
        return web.json_response({"error": f"{exc.reason} [{exc.status}]"}, status=exc.status)
    except AppError as exc:
        if isinstance(exc, UserError):
            log.warning("User error on %s %s: %s", request.method, _describe_path(request), exc)
            return web.json_response({"error": str(exc)}, status=exc.status_code)
        else:
            log.error("App error on %s %s: %s", request.method, _describe_path(request), exc)
            return web.json_response(
                {"error": f"Internal server error [{ErrorCode.INTERNAL_ERROR}]"}, status=exc.status_code
            )
    except Exception:
        log.exception("Unhandled exception on %s %s", request.method, _describe_path(request))
        return web.json_response(
            {"error": f"Internal server error [{ErrorCode.INTERNAL_ERROR}]"}, status=500
        )


def _get_api_token() -> str:
    return os.environ.get("MD_API_TOKEN", "").strip()


def validate_api_token() -> None:
    """Raise SystemExit if MD_API_TOKEN is missing — call once at startup."""
    if not _get_api_token():
        raise SystemExit("MD_API_TOKEN must be set")


@web.middleware
async def auth_middleware(
    request: web.Request,
    handler: _Handler,
) -> web.StreamResponse:
    """Verify Bearer token on all routes under AUTH_PREFIX."""
    if request.path.startswith(f"{AUTH_PREFIX}/") and request.path not in _PUBLIC_PATHS:
        api_token = _get_api_token()
        if not api_token:
            raise AppError("MD_API_TOKEN not configured", ErrorCode.INTERNAL_ERROR)
        auth = request.headers.get("Authorization", "")
        # As bytes: ``compare_digest`` refuses text with a character outside ASCII,
        # and a header can hold one, or a byte that is not text at all. aiohttp
        # then gives a character that a plain ``encode()`` refuses:
        # ``surrogatepass`` encodes any text.
        sent = auth.encode("utf-8", "surrogatepass")
        if not hmac.compare_digest(sent, f"Bearer {api_token}".encode()):
            raise UserError("Unauthorized", ErrorCode.UNAUTHORIZED)
    return await handler(request)
