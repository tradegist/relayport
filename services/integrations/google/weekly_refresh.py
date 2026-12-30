"""Keeps the Google connections nobody used for a week alive.

Google ends a refresh token that was not used for six months. Using each
one weekly also finds a connection that ended, before a trade needs it. The
same look sends the emails about an ended access that could not be sent.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from relay_core.console_db.all_owners import list_quiet_google_connections_of_all_owners
from relay_core.console_db.connection import connect
from relay_core.owner_id import OwnerId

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
# Google itself is then taken to be down, and the look stops.
_MAX_FAILURES_IN_A_ROW = 3


@dataclass(frozen=True, slots=True)
class RefreshLook:
    """What one look for quiet connections did."""

    refreshed_count: int
    # ``(owner, connection id)`` of the quiet connections whose last try got
    # no usable answer from Google, the one tried longest ago first.
    failed: tuple[tuple[OwnerId, str], ...]


def refresh_quiet_connections(
    connections: GoogleConnections,
    clock: Callable[[], float] = time.time,
    *,
    failed_before: tuple[tuple[OwnerId, str], ...] = (),
) -> RefreshLook:
    """Refresh each connection that was quiet for a week.

    Blocking (SQLite and HTTP), one connection at a time. A connection that
    fails is tried again at the next look. *failed_before* is ``failed`` of
    the look before: those are tried after the others, the one tried longest
    ago first, so that connections that keep failing cannot stop every look
    before it reaches the rest.
    """
    connections.tell_owners_of_untold_endings()
    refreshed_before = int(clock()) - QUIET_AFTER_S
    with connect() as conn:
        quiet = list_quiet_google_connections_of_all_owners(
            conn, refreshed_before=refreshed_before,
        )
    place_in_failed_before = {
        connection: place for place, connection in enumerate(failed_before)
    }
    # Stable: those that did not fail before come first, the quietest first.
    quiet.sort(key=lambda connection: place_in_failed_before.get(connection, -1))
    failed: list[tuple[OwnerId, str]] = []
    tried_count = 0
    refreshed_count = 0
    failures_in_a_row = 0
    for owner_id, connection_id in quiet:
        tried_count += 1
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
            failed.append((owner_id, connection_id))
            failures_in_a_row += 1
            if failures_in_a_row >= _MAX_FAILURES_IN_A_ROW:
                break
        except Exception:
            log.exception("Google connection %s: weekly refresh failed", connection_id)
    # One that this look did not reach stays failed, ahead of those it tried.
    still_failed = [
        connection for connection in quiet[tried_count:]
        if connection in place_in_failed_before
    ]
    return RefreshLook(refreshed_count, (*still_failed, *failed))


async def run_weekly_refresh(connections: GoogleConnections) -> None:
    """Look for quiet connections every hour, forever."""
    failed: tuple[tuple[OwnerId, str], ...] = ()
    while True:
        try:
            look = await asyncio.to_thread(
                refresh_quiet_connections, connections, failed_before=failed,
            )
            failed = look.failed
        except Exception:
            log.exception("Weekly refresh of the Google connections failed — will try again")
        await asyncio.sleep(CHECK_INTERVAL_S)
