"""Relay service entry point — multi-relay poller + listener orchestrator.

Reads RELAYS env var, loads each adapter via the registry, then:
- Starts an HTTP API server (health + per-relay poll endpoints)
- Starts a poll loop per PollerConfig
- Starts a WS listener per relay (if enabled)
"""

import asyncio
import logging
import os
import sqlite3
import sys
import time

from . import BrokerRelay, StartupContext
from .alerter import send_alert
from .console.auth.users import sync_admin_from_env
from .console.settings import is_web_console_enabled
from .console_db.connection import connect as connect_console_db
from .console_db.migration import adopt_legacy_notifiers, copy_legacy_console_db
from .console_db.settings import LEGACY_CONSOLE_DB_FILE_NAME
from .console_db.users import owner_id_of_user
from .context import init_relays
from .dedup import get_retention_days
from .deliveries.migration import migrate_legacy_deliveries_db
from .deliveries.recorder import RetryNotQueuedError
from .deliveries.retries import run_delivery_retries, validate_delivery_settings
from .deliveries.settings import LEGACY_DELIVERIES_DB_FILE_NAME
from .deliveries.store import connect as connect_deliveries_db
from .health import OutageAlert, OutageTracker, format_duration
from .listener_engine import start_listener
from .notifier import NotificationError
from .owner_id import OwnerId
from .poller_engine import (
    FetchConfigError,
    FetchError,
    init_dedup_db,
    poll_once,
    prune_old,
)
from .registry import load_relays
from .routes import start_api_server
from .versioned_db import SchemaVersionError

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
        except (NotificationError, RetryNotQueuedError):
            # The broker fetch worked — delivery failures are alerted by
            # the notifier itself, per destination.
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


def prepare_console_dbs(*, now: int) -> OwnerId:
    """Bring the console db and the deliveries db to this build's schema.

    The first thing a start does with the web console on, before anything
    else opens either file:

    1. A console db without a schema version (``console.db``) is copied into
       the console db.
    2. The admin is created or updated from env. Sign-in needs its row, and
       a password changed in env must end the admin's sessions before the
       API serves a request.
    3. The notifiers of that copied file, and the rows of a deliveries db
       without a schema version (``deliveries.db``), are given to the admin.

    Each step is safe to run again: a start that was interrupted is
    finished by the next one. Nothing here touches the dedup or the
    metadata db, so no trade is sent again.

    Blocking (SQLite, Argon2).

    Returns the admin's owner id: the admin owns every relay defined in env.

    Raises:
        SystemExit: When a file has a schema version this build does not
            read, or cannot be read or written.
    """
    try:
        if copy_legacy_console_db():
            log.info(
                "Web console: the console db was made from the file of an "
                "earlier version, which is left as it is"
            )
        owner_id = owner_id_of_user(sync_admin_from_env(now=now))
        with connect_console_db() as conn:
            adopted_count = adopt_legacy_notifiers(conn, owner_id)
        if adopted_count:
            log.info(
                "Web console: %d notifier(s) of the earlier console db now "
                "belong to the admin", adopted_count,
            )
        if migrate_legacy_deliveries_db(owner_id):
            log.info(
                "Web console: the deliveries db was made from the file of an "
                "earlier version, with its rows given to the admin"
            )
        # Opened once here so that a file this build cannot read stops the
        # start, not the first delivery.
        with connect_deliveries_db():
            pass
    except SchemaVersionError as exc:
        raise SystemExit(
            f"{exc}. A file written by a newer RelayPort needs that version. If "
            "CONSOLE_DB_PATH or DELIVERIES_DB_PATH names a file kept from an "
            "older RelayPort, set it to a new file name in the same directory, "
            f"and name the older file {LEGACY_CONSOLE_DB_FILE_NAME} (console db) "
            f"or {LEGACY_DELIVERIES_DB_FILE_NAME} (deliveries db): only a file "
            "with that name is copied into the new one. If a file with the older "
            "file's name plus -wal is next to it, rename that one the same way: "
            "it can hold rows not yet in the older file."
        ) from exc
    except (sqlite3.Error, OSError) as exc:
        # The type only: the message can hold a file path.
        raise SystemExit(
            "Cannot prepare the web console's databases "
            f"({type(exc).__name__}) — check CONSOLE_DB_PATH, DELIVERIES_DB_PATH "
            "and the relay-config volume"
        ) from exc
    return owner_id


async def amain() -> None:
    """Load all relays, start API server, pollers, and listeners."""
    configure_logging()
    # With the web console on, the admin owns every relay defined in env.
    env_relays_owner_id = (
        prepare_console_dbs(now=int(time.time())) if is_web_console_enabled() else None
    )
    relays = load_relays(env_relays_owner_id)
    init_relays(relays)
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
    if deliveries_db_enabled:
        validate_delivery_settings()

    await start_api_server(relays)

    # Held for the life of the process so the task is not garbage-collected.
    background_tasks: set[asyncio.Task[None]] = set()
    if deliveries_db_enabled:
        retries_task = asyncio.get_running_loop().create_task(run_delivery_retries())
        background_tasks.add(retries_task)
        retries_task.add_done_callback(background_tasks.discard)
        log.info("Deliveries db enabled — retry worker started")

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

    # Keep the main coroutine alive
    await asyncio.Event().wait()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    if "--help" in sys.argv:
        print("Usage: python -m relay_core.main")
        print("  Starts the multi-relay service (pollers + listeners + API)")
        sys.exit(0)
    main()
