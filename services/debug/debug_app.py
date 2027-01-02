"""Debug webhook inbox — captures webhook payloads for inspection."""

import hmac
import json
import logging
import os
from datetime import UTC, datetime

from aiohttp import web

_LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
logging.basicConfig(
    level=getattr(logging, _LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("debug-webhook")

HTTP_PORT = 9000

PayloadEntry = dict[str, object]

_debug_path_key = web.AppKey("debug_path", str)
_max_payloads_key = web.AppKey("max_payloads", int)
_inbox_key = web.AppKey("inbox", list)


def _get_debug_webhook_path() -> str:
    return os.environ.get("DEBUG_WEBHOOK_PATH", "").strip()


def _get_max_payloads() -> int:
    raw = os.environ.get("MAX_DEBUG_WEBHOOK_PAYLOADS", "100").strip()
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(
            f"Invalid MAX_DEBUG_WEBHOOK_PAYLOADS={raw!r} — must be an integer"
        ) from None

    if value < 0:
        raise SystemExit(
            f"Invalid MAX_DEBUG_WEBHOOK_PAYLOADS={raw!r} — must be >= 0"
        )

    return min(value, 150)


# A request carrying this header is answered with the status it names
# instead of being captured, so a developer can watch how the relay treats
# a failing destination. A webhook notifier sends it as its custom header.
RESPOND_STATUS_HEADER = "X-Debug-Respond-Status"
_MIN_FORCED_STATUS = 400
_MAX_FORCED_STATUS = 599


def _read_forced_status(request: web.Request) -> int | None:
    """Return the failure status the sender asked for, or None when it asked for none.

    Raises:
        web.HTTPBadRequest: When the header is not an integer from 400 to 599.
    """
    raw = request.headers.get(RESPOND_STATUS_HEADER, "").strip()
    if not raw:
        return None
    try:
        status = int(raw)
    except ValueError:
        status = 0
    if not _MIN_FORCED_STATUS <= status <= _MAX_FORCED_STATUS:
        raise web.HTTPBadRequest(
            text=(
                f"Invalid {RESPOND_STATUS_HEADER}={raw!r} — must be an integer "
                f"from {_MIN_FORCED_STATUS} to {_MAX_FORCED_STATUS}"
            ),
        )
    return status


def _path_matches(request: web.Request) -> bool:
    path = request.match_info.get("path", "")
    debug_path: str = request.app[_debug_path_key]
    # The path is the only secret of the inbox: compared in constant time, as
    # bytes, because ``compare_digest`` refuses text outside ASCII.
    # ``surrogatepass`` encodes any text, also what a plain ``encode()`` refuses.
    sent = path.encode("utf-8", "surrogatepass")
    if not debug_path or not hmac.compare_digest(sent, debug_path.encode()):
        raise web.HTTPNotFound()
    return True


async def handle_post(request: web.Request) -> web.Response:
    """Capture incoming webhook payload and headers.

    With ``X-Debug-Respond-Status`` the payload is rejected with that status
    and is not captured: the inbox then holds only what was accepted.
    """
    _path_matches(request)

    forced_status = _read_forced_status(request)
    if forced_status is not None:
        log.info(
            "Rejected webhook payload with HTTP %d (%s header)",
            forced_status, RESPOND_STATUS_HEADER,
        )
        return web.json_response(
            {"error": f"Rejected on request: {RESPOND_STATUS_HEADER}={forced_status}"},
            status=forced_status,
        )

    try:
        payload = await request.json()
    except Exception:
        payload = (await request.read()).decode("utf-8", errors="replace")

    headers = dict(request.headers)

    entry: PayloadEntry = {
        "payload": payload,
        "headers": headers,
        "received_at": datetime.now(UTC).isoformat(),
    }

    inbox: list[PayloadEntry] = request.app[_inbox_key]
    max_payloads: int = request.app[_max_payloads_key]
    inbox.append(entry)
    while len(inbox) > max_payloads:
        inbox.pop(0)

    log.info("Captured webhook payload (%d/%d stored)", len(inbox), max_payloads)
    log.debug("Entry:\n%s", json.dumps(entry, indent=2, default=str))

    return web.json_response({"payload": payload, "headers": headers})


async def handle_get(request: web.Request) -> web.Response:
    """Return all stored payloads."""
    _path_matches(request)
    inbox: list[PayloadEntry] = request.app[_inbox_key]
    return web.json_response({"payloads": inbox, "count": len(inbox)})


async def handle_delete(request: web.Request) -> web.Response:
    """Clear all stored payloads."""
    _path_matches(request)
    inbox: list[PayloadEntry] = request.app[_inbox_key]
    inbox.clear()
    log.info("Debug webhook inbox cleared")
    return web.json_response({"cleared": True})


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response(
        {"status": "ok", "debug_path_configured": bool(request.app[_debug_path_key])}
    )


def create_app() -> web.Application:
    app = web.Application()
    app[_debug_path_key] = _get_debug_webhook_path()
    app[_max_payloads_key] = _get_max_payloads()
    app[_inbox_key] = []
    app.router.add_post("/debug/webhook/{path}", handle_post)
    app.router.add_get("/debug/webhook/{path}", handle_get)
    app.router.add_delete("/debug/webhook/{path}", handle_delete)
    app.router.add_get("/health", handle_health)
    return app


if __name__ == "__main__":
    debug_path = _get_debug_webhook_path()
    max_payloads = _get_max_payloads()
    if debug_path:
        log.info(
            "Debug webhook inbox starting on port %d (path=/debug/webhook/%s, max=%d)",
            HTTP_PORT,
            debug_path,
            max_payloads,
        )
    else:
        log.info(
            "Debug webhook inbox starting on port %d (no DEBUG_WEBHOOK_PATH — all requests return 404)",
            HTTP_PORT,
        )
    web.run_app(create_app(), host="0.0.0.0", port=HTTP_PORT, print=None)
