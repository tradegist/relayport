"""Keeps the Google connections nobody used for a week alive.

Google ends a refresh token that was not used for six months. Using each
one weekly also finds a connection that ended, before a trade needs it.
"""

import asyncio
import logging
import time
from collections.abc import Callable

from relay_core.console_db.all_owners import list_quiet_google_connections_of_all_owners
from relay_core.console_db.connection import connect

from .connections import GoogleConnections
from .errors import (
    ConnectionEndedError,
    ConnectionNotFoundError,
    GoogleClientRefusedError,
    GoogleUnavailableError,
)

log = logging.getLogger("google.weekly_refresh")

QUIET_AFTER_S = 7 * 24 * 3600
# Seconds between two looks for quiet connections.
CHECK_INTERVAL_S = 3600
# Google itself is then down. The next look starts again.
_MAX_FAILURES_IN_A_ROW = 3


def refresh_quiet_connections(
    connections: GoogleConnections, clock: Callable[[], float] = time.time,
) -> int:
    """Refresh each connection that was quiet for a week. Returns how many were.

    Blocking (SQLite and HTTP), one connection at a time. A connection that
    fails is tried again at the next look.
    """
    refreshed_before = int(clock()) - QUIET_AFTER_S
    with connect() as conn:
        quiet = list_quiet_google_connections_of_all_owners(
            conn, refreshed_before=refreshed_before,
        )
    refreshed_count = 0
    failures_in_a_row = 0
    for owner_id, connection_id in quiet:
        try:
            if connections.refresh_if_quiet(
                owner_id, connection_id, refreshed_before=refreshed_before,
            ):
                refreshed_count += 1
            failures_in_a_row = 0
        except (ConnectionNotFoundError, ConnectionEndedError):
            # Disconnected meanwhile, or ended: recorded and logged already.
            failures_in_a_row = 0
        except GoogleClientRefusedError:
            # The host was told. Every other connection would fail the same way.
            break
        except GoogleUnavailableError as exc:
            log.warning("Google connection %s: weekly refresh failed (%s)", connection_id, exc)
            failures_in_a_row += 1
            if failures_in_a_row >= _MAX_FAILURES_IN_A_ROW:
                break
        except Exception:
            log.exception("Google connection %s: weekly refresh failed", connection_id)
    return refreshed_count


async def run_weekly_refresh(connections: GoogleConnections) -> None:
    """Look for quiet connections every hour, forever."""
    while True:
        try:
            await asyncio.to_thread(refresh_quiet_connections, connections)
        except Exception:
            log.exception("Weekly refresh of the Google connections failed — will try again")
        await asyncio.sleep(CHECK_INTERVAL_S)
