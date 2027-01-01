"""HTTP routes — health check and per-relay on-demand poll.

Routes:
    GET  /health                                — unauthenticated status check
    POST /relays/{relay_id}/poll/{poll_idx}     — authenticated on-demand poll
    POST /relays/{relay_id}/fake-fill           — development only, registered
                                                  on the local stack, or while
                                                  DEBUG_WEBHOOK_PATH is set
                                                  (see ``fake_fill.py``)
    POST /relays/{relay_id}/fake-failing-days   — development only, registered
                                                  on the local stack alone (see
                                                  ``fake_failing_days.py``)

When ``WEB_CONSOLE_ENABLED`` is on, the web console API is also served
under ``/console/api`` with its own session auth — see ``relay_core.console``.
"""

import asyncio
import logging
import os
from collections.abc import Sequence

from aiohttp import web

from .. import BrokerRelay
from ..console.app import setup_console
from ..console.auth.middleware import console_auth_middleware
from ..console.settings import is_web_console_enabled
from ..integration import Integration
from ..made_up_fills import are_made_up_fills_accepted
from ..poller_engine import FetchError, poll_once
from ..relay_id import RelayId
from ..relay_models import HealthResponse, RunPollResponse
from .access_log import PathOnlyAccessLogger
from .fake_failing_days import setup_fake_failing_days
from .fake_fill import setup_fake_fill
from .middlewares import AUTH_PREFIX, auth_middleware

log = logging.getLogger("routes")

_RELAYS_KEY: web.AppKey[dict[RelayId, BrokerRelay]] = web.AppKey("relays")


async def handle_health(request: web.Request) -> web.Response:
    """GET /health — unauthenticated status check."""
    resp = HealthResponse(status="ok")
    return web.json_response(resp.model_dump())


async def handle_poll(request: web.Request) -> web.Response:
    """POST /relays/{relay_id}/poll/{poll_idx} — trigger an on-demand poll."""
    relay_id = RelayId(request.match_info["relay_id"])
    poll_idx_raw = request.match_info["poll_idx"]
    relays: dict[RelayId, BrokerRelay] = request.app[_RELAYS_KEY]

    relay = relays.get(relay_id)
    if relay is None:
        return web.json_response(
            {"error": f"Unknown relay: {relay_id!r}"}, status=404,
        )

    if not relay.poller_configs:
        return web.json_response(
            {"error": f"Relay {relay_id!r} has no pollers"}, status=400,
        )

    try:
        poll_idx_1based = int(poll_idx_raw)
    except ValueError:
        return web.json_response(
            {"error": f"Invalid poll index: {poll_idx_raw!r} (must be a positive integer)"}, status=400,
        )

    if poll_idx_1based < 1:
        return web.json_response(
            {"error": f"Invalid poll index: {poll_idx_raw!r} (must be a positive integer)"}, status=400,
        )

    poll_idx = poll_idx_1based - 1  # 1-based → 0-based
    if poll_idx >= len(relay.poller_configs):
        n = len(relay.poller_configs)
        return web.json_response(
            {"error": f"Poller {poll_idx_raw} not configured "
             f"(relay {relay_id!r} has {n}, use 1-{n})"}, status=404,
        )

    # Parse optional replay count from body
    replay = 0
    if request.body_exists:
        try:
            body = await request.json()
        except Exception:
            return web.json_response(
                {"error": "Request body must be valid JSON"}, status=400,
            )
        if not isinstance(body, dict):
            return web.json_response(
                {"error": "Request body must be a JSON object"}, status=400,
            )
        raw_replay = body.get("replay")
        if raw_replay is not None:
            try:
                replay = int(raw_replay)
            except (TypeError, ValueError):
                return web.json_response(
                    {"error": f"Invalid replay value: {raw_replay!r}"}, status=400,
                )
            if replay < 0:
                return web.json_response(
                    {"error": "replay must be >= 0"}, status=400,
                )

    # Acquire the per-poller lock (fail-fast if already running)
    poll_lock = relay.poll_locks[poll_idx] if relay.poll_locks else None
    if poll_lock is not None:
        try:
            await asyncio.wait_for(poll_lock.acquire(), timeout=0.01)
        except TimeoutError:
            return web.json_response(
                {"error": "Poll already in progress"}, status=409,
            )
    try:
        trades = await asyncio.to_thread(
            poll_once,
            relay_id=relay.id,
            poller_index=poll_idx,
            replay=replay,
        )

        resp = RunPollResponse(trades=trades)
        return web.json_response(resp.model_dump())
    except FetchError as exc:
        # Broker-side failure, not ours: the message is the adapter's
        # credential-free description (e.g. an expired Flex token).
        log.error("On-demand poll fetch failed for relay %s poller %s: %s",
                  relay_id, poll_idx_raw, exc)
        return web.json_response({"error": f"Broker fetch failed: {exc}"}, status=502)
    except Exception:
        log.exception("On-demand poll failed for relay %s poller %s", relay_id, poll_idx_raw)
        return web.json_response({"error": "Internal server error"}, status=500)
    finally:
        if poll_lock is not None:
            poll_lock.release()


# ── App factory ──────────────────────────────────────────────────────


def get_api_port() -> int:
    """Read API_PORT from env (default 8000)."""
    raw = os.environ.get("API_PORT", "").strip()
    if not raw:
        return 8000
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(
            f"Invalid API_PORT={raw!r} — must be an integer"
        ) from None


def create_app(
    relays: list[BrokerRelay], integrations: Sequence[Integration] = (),
    *, is_local_stack: bool = False,
) -> web.Application:
    """Build the aiohttp Application with all routes wired.

    The endpoints of *integrations* are part of the web console API.
    *is_local_stack* adds the fake-fill route without the debug inbox, and
    the fake-failing-days route.
    """
    # With the flag off the console's middleware and routes are not installed
    # at all, so the application is exactly what it was before the console.
    console_enabled = is_web_console_enabled()
    middlewares = [auth_middleware]
    if console_enabled:
        middlewares.append(console_auth_middleware)
    app = web.Application(middlewares=middlewares)

    # Index relays by id for O(1) lookup in handlers.
    relay_map: dict[RelayId, BrokerRelay] = {r.id: r for r in relays}
    app[_RELAYS_KEY] = relay_map

    app.router.add_get("/health", handle_health)
    app.router.add_post(f"{AUTH_PREFIX}/{{relay_id}}/poll/{{poll_idx}}", handle_poll)

    if console_enabled:
        setup_console(app, relay_map, integrations)

    # Development only. Outside the local stack it exists only while every
    # notifier sends to the debug inbox, so a made-up trade can never reach a
    # real destination there.
    if are_made_up_fills_accepted(is_local_stack=is_local_stack):
        setup_fake_fill(app, relay_map)
    # Local stack only, whatever else is set: it changes how long a notifier has
    # been failing.
    if is_local_stack and console_enabled:
        setup_fake_failing_days(app)

    return app


async def start_api_server(
    relays: list[BrokerRelay], integrations: Sequence[Integration] = (),
    *, is_local_stack: bool = False,
) -> web.Application:
    """Start the HTTP server (non-blocking) and return its application.

    With the web console on, the access log holds no query and no referrer.
    """
    app = create_app(relays, integrations, is_local_stack=is_local_stack)
    runner = (
        web.AppRunner(app, access_log_class=PathOnlyAccessLogger)
        if is_web_console_enabled() else web.AppRunner(app)
    )
    await runner.setup()
    port = get_api_port()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info("API server listening on 0.0.0.0:%d", port)
    return app
