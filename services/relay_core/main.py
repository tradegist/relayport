"""Relay service entry point — multi-relay poller + listener orchestrator.

Reads RELAYS env var, loads each adapter via the registry, then:
- Starts an HTTP API server (health + per-relay poll endpoints)
- Starts a poll loop per PollerConfig
- Starts a WS listener per relay (if enabled)
"""

import argparse
import asyncio
import logging
import os
import signal
import time
from collections.abc import Sequence

from integrations.google.integration import build_google_integration

from . import BrokerRelay, StartupContext
from .alerter import send_alert
from .console.settings import is_web_console_enabled
from .console.state import CONSOLE_STATE_KEY
from .console_dbs import delete_latest_trades_of_relays_not_loaded, prepare_console_dbs
from .context import init_relays
from .dedup import get_retention_days
from .deliveries.latest_trade_recorder import start_latest_trade_recorder
from .deliveries.recorder import RetryNotQueuedError
from .deliveries.retries import run_delivery_retries, validate_delivery_settings
from .deliveries.trade_queue.failing_notifiers.pause_job import FailingNotifierPauseJob
from .deliveries.trade_queue.limits import STOP_WAIT_S
from .deliveries.trade_queue.queueing import TradesNotQueuedError
from .deliveries.trade_queue.running import RunningTradeQueue, start_trade_queue
from .health import OutageAlert, OutageTracker, format_duration
from .integration import Integration
from .listener_engine import start_listener
from .notifier import NotificationError
from .notifier.debug_inbox import debug_webhook_url
from .notifier.google_sheet.sheet_access import register_sheet_access
from .poller_engine import (
    FetchConfigError,
    FetchError,
    init_dedup_db,
    poll_once,
    prune_old,
)
from .registry import load_relays
from .routes import start_api_server

log = logging.getLogger("relays")

# After a fetch the broker rejected outright (FetchConfigError: expired
# token, invalid query), wait this long instead of the poll interval. More
# failed attempts cannot succeed and can arm broker lockouts — IBKR answers
# [1025] after ~10 consecutive failures, which then masks a fixed token.
# A redeploy with the fix restarts the poller immediately.
NEEDS_ACTION_PAUSE_S = 2 * 3600


def configure_logging() -> None:
    """Set up root logging level and format.

    Called once from ``amain()`` so the level respects env vars at startup
    rather than at import time.  Relay-specific log filters (e.g. token
    redaction) are registered later via the startup lifecycle.
    """
    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    logging.basicConfig(
        level=getattr(logging, level_name, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


async def _poll_loop(
    relay: BrokerRelay,
    poller_index: int,
) -> None:
    """Run poll_once in a thread at regular intervals for one poller.

    Every cycle reports to the poller's ``OutageTracker``, which emails the
    operator once the broker fetch has kept failing for
    ``relay.outage_alert_after_s``.
    """
    config = relay.poller_configs[poller_index]
    poll_lock = relay.poll_locks[poller_index]
    relay_log = logging.getLogger(f"poller.{relay.id}")
    if poller_index > 0:
        relay_log = logging.getLogger(f"poller.{relay.id}.{poller_index}")
    component = "poller"
    if len(relay.poller_configs) > 1:
        component = f"poller {poller_index + 1}"
    outage = OutageTracker(relay.id, component, relay.outage_alert_after_s)

    while True:
        alert: OutageAlert | None
        delay = config.interval
        try:
            async with poll_lock:
                await asyncio.to_thread(
                    poll_once,
                    relay_id=relay.id,
                    poller_index=poller_index,
                )
        except FetchError as exc:
            relay_log.error("Poll fetch failed: %s", exc)
            needs_action = isinstance(exc, FetchConfigError)
            if needs_action:
                delay = max(config.interval, NEEDS_ACTION_PAUSE_S)
                relay_log.warning(
                    "Broker rejected the configuration — pausing this poller for %s"
                    " (redeploy with the fix to resume at once)",
                    format_duration(delay),
                )
            alert = outage.record_failure(
                str(exc), needs_action=needs_action,
                retry_in_s=delay if needs_action else None,
            )
        except (NotificationError, RetryNotQueuedError, TradesNotQueuedError):
            # The broker fetch worked — delivery failures are alerted by
            # the notifier itself, per destination, and a trade queue that
            # cannot be written by notify(), to the host.
            relay_log.exception("Poll cycle failed")
            alert = outage.record_success()
        except Exception as exc:
            relay_log.exception("Poll cycle failed")
            # Type only: an arbitrary exception message may carry a URL
            # with credentials, and the alert leaves the host.
            alert = outage.record_failure(
                f"Poll cycle crashed with {type(exc).__name__} — see relay logs",
            )
        else:
            alert = outage.record_success()
        if alert is not None:
            await asyncio.to_thread(
                send_alert, subject=alert.subject, body=alert.body, key=alert.key,
            )

        relay_log.debug("Next poll in %ds", delay)
        await asyncio.sleep(delay)


async def _run_listener(relay: BrokerRelay) -> None:
    """Run the WS listener, isolating crashes from pollers."""
    if relay.listener_config is None:
        return
    try:
        await start_listener(relay_id=relay.id)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("[%s] Listener crashed — pollers continue", relay.id)


def hide_request_urls_in_logs() -> None:
    """Stop httpx from logging the URL of every request it sends.

    httpx logs them at INFO, and httpcore, below it, logs headers at DEBUG.
    With the web console on, a webhook URL is a value that is stored
    encrypted, the address of a request to an external service can hold a file
    id, and a header can hold a token: none may be readable in the logs,
    whatever LOG_LEVEL is.
    """
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def register_integrations_with_notifiers(integrations: Sequence[Integration]) -> None:
    """Give the notifiers of the core what they write through."""
    for integration in integrations:
        if integration.sheet_access is not None:
            register_sheet_access(integration.sheet_access)


async def amain(*, is_local_stack: bool) -> None:
    """Load all relays, start API server, pollers, and listeners."""
    configure_logging()
    if debug_webhook_url():
        # Once, here: the notifiers are built again and again while the relay runs.
        log.info("DEBUG_WEBHOOK_PATH is set — every notifier sends to the debug inbox")
    env_relays_owner_id = None
    integrations: list[Integration] = []
    if is_web_console_enabled():
        hide_request_urls_in_logs()
        # First: a missing setting stops the start before anything is written.
        integrations = [build_google_integration()]
        # Before the relays load: their notifiers may write at once.
        register_integrations_with_notifiers(integrations)
        # The admin owns every relay defined in env.
        env_relays_owner_id = prepare_console_dbs(now=int(time.time()))
    relays = load_relays(env_relays_owner_id, is_local_stack=is_local_stack)
    init_relays(relays)
    if env_relays_owner_id is not None:
        delete_latest_trades_of_relays_not_loaded(
            env_relays_owner_id, [relay.id for relay in relays],
        )
    if not relays:
        log.info("No relays configured (RELAYS is empty) — running API server only")

    # Run relay startup lifecycle — collect and apply cross-cutting hooks
    # (e.g. log filters) registered by individual adapters.
    ctx = StartupContext()
    for relay in relays:
        if relay.on_start is not None:
            relay.on_start(ctx)
    ctx.apply()

    if relays:
        # One-time startup prune
        dedup_conn = init_dedup_db()
        prune_old(dedup_conn, days=get_retention_days())
        dedup_conn.close()

    # Initialize per-poller locks before the API server so handle_poll()
    # always sees them (avoids lockless on-demand polls during startup).
    for relay in relays:
        relay.poll_locks = [asyncio.Lock() for _ in relay.poller_configs]

    # The deliveries db exists only with the web console: its rows are
    # keyed on the notifier ids of the console db.
    deliveries_db_enabled = is_web_console_enabled()
    trade_queue: RunningTradeQueue | None = None
    if deliveries_db_enabled:
        validate_delivery_settings()
        # Before the API server: a fake fill can arrive as soon as it listens.
        start_latest_trade_recorder()
        trade_queue = start_trade_queue()
        log.info("Trade queue started")

    app = await start_api_server(relays, integrations, is_local_stack=is_local_stack)

    # Held for the life of the process so the task is not garbage-collected.
    background_tasks: set[asyncio.Task[None]] = set()
    if deliveries_db_enabled:
        retries_task = asyncio.get_running_loop().create_task(run_delivery_retries())
        background_tasks.add(retries_task)
        retries_task.add_done_callback(background_tasks.discard)
        log.info("Deliveries db enabled — retry worker started")

        console = app[CONSOLE_STATE_KEY]
        pause_task = asyncio.get_running_loop().create_task(
            FailingNotifierPauseJob(console.relays, console.mutation_lock).run_forever(),
        )
        background_tasks.add(pause_task)
        pause_task.add_done_callback(background_tasks.discard)

    for integration in integrations:
        for job in integration.background_jobs:
            job_task = asyncio.get_running_loop().create_task(job())
            background_tasks.add(job_task)
            job_task.add_done_callback(background_tasks.discard)
        log.info(
            "[%s] Integration ready (%d background job(s))",
            integration.name, len(integration.background_jobs),
        )

    # Start poll loops + listeners
    for relay in relays:
        for idx in range(len(relay.poller_configs)):
            asyncio.create_task(  # noqa: RUF006
                _poll_loop(relay, idx),
            )
            log.info(
                "[%s] Poller %d started (interval=%ds)",
                relay.id, idx, relay.poller_configs[idx].interval,
            )

        if relay.listener_config is not None:
            asyncio.create_task(  # noqa: RUF006
                _run_listener(relay),
            )
            log.info(
                "[%s] Listener started (debounce=%dms)",
                relay.id, relay.listener_config.debounce_ms,
            )

    if trade_queue is None:
        # Keep the main coroutine alive
        await asyncio.Event().wait()
        return
    await _stop_trade_queue_on_signal(trade_queue)


async def _stop_trade_queue_on_signal(trade_queue: RunningTradeQueue) -> None:
    """Wait for the stop signal, let the trade queue finish its writes, and end the process.

    A write that is cut is sent again by the next start, and the
    destination may then hold its trades twice. So on a stop, the queue
    begins no new write and those going on get most of the time Docker
    allows before it kills the process.

    Nothing else is stopped in order: polls, listeners and webhook sends end
    with the process, as they do when it is killed.
    """
    stop_requested = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop_requested.set)
    await stop_requested.wait()
    log.info("Stop signal received — the trade queue begins no new write")
    all_ended = await asyncio.to_thread(trade_queue.stop, STOP_WAIT_S)
    if not all_ended:
        log.warning(
            "A write of the trade queue was still going on after %g s — the next "
            "start sends its part again", STOP_WAIT_S,
        )
    logging.shutdown()
    os._exit(0)


def parse_is_local_stack(arguments: Sequence[str] | None = None) -> bool:
    """Return whether the command line has ``--local-stack``.

    *arguments* default to those of the process. An unknown or shortened
    argument ends it.
    """
    parser = argparse.ArgumentParser(
        prog="python -m relay_core.main",
        description="Starts the multi-relay service (pollers + listeners + API).",
        allow_abbrev=False,
    )
    # An argument and not an env var: an env file can be copied to the
    # droplet, and cannot add an argument. Only docker-compose.local.yml
    # passes it.
    parser.add_argument(
        "--local-stack", action="store_true",
        help="this is the local stack: accept made-up fills (make fake-fill) and send "
             "them to the notifiers' own destinations",
    )
    return bool(parser.parse_args(arguments).local_stack)


def main() -> None:
    asyncio.run(amain(is_local_stack=parse_is_local_stack()))


if __name__ == "__main__":
    main()
