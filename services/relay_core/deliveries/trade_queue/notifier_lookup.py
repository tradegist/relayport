"""The notifier a waiting trade is owed to, as it is stored now.

Read afresh for every part, so a notifier that its owner corrected, paused,
moved to other relays or deleted is used as it is at that moment.

The worker builds the notifier, because it writes with it. The upkeep only
reads two settings of it every minute, so it builds none and reads every
notifier of a pass on one connection (``open_stored_notifier_settings``).
"""

import contextlib
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass

from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.notifiers import OwnedNotifiers
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.base_record import TradeQueueSettings
from relay_core.notifier.records import build_notifier, record_from_row
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId


@dataclass(frozen=True, slots=True)
class StoredNotifier:
    """One of an owner's notifiers, built from its stored record."""

    notifier: BaseNotifier
    is_enabled: bool
    # The relays it sends for. None: every relay of its owner.
    relay_ids: tuple[RelayId, ...] | None

    def sends_for(self, relay_id: RelayId) -> bool:
        return self.relay_ids is None or relay_id in self.relay_ids


# Returns None when the owner has no notifier with that id.
LoadNotifier = Callable[[OwnerId, str], StoredNotifier | None]


def load_stored_notifier(owner_id: OwnerId, notifier_id: str) -> StoredNotifier | None:
    """Read one notifier of *owner_id* from the console db and build it.

    None when it was deleted, and for an id that is another owner's notifier.

    Raises:
        sqlite3.Error: When the console db cannot be read.
        StoreCorruptError: When the stored notifier cannot be read back.
    """
    with connect_console_db() as conn:
        row = OwnedNotifiers(conn, owner_id).get_notifier(notifier_id)
    if row is None:
        return None
    record = record_from_row(row)
    return StoredNotifier(
        notifier=build_notifier(record),
        is_enabled=record.enabled,
        relay_ids=None if record.relays is None else tuple(record.relays),
    )


@dataclass(frozen=True, slots=True)
class StoredNotifierSettings:
    """What the upkeep reads of one of an owner's notifiers, which is not built for it."""

    # None for a type that is no ``QueuedNotifier``.
    trade_queue_settings: TradeQueueSettings | None
    # When it was last turned on. None when it never was.
    turned_on_at: str | None


# Returns None when the owner has no notifier with that id.
ReadNotifierSettings = Callable[[OwnerId, str], StoredNotifierSettings | None]
# Gives what reads the settings for as long as it is open.
OpenNotifierSettings = Callable[[], AbstractContextManager[ReadNotifierSettings]]


@contextlib.contextmanager
def open_stored_notifier_settings() -> Iterator[ReadNotifierSettings]:
    """Open the console db, and give what reads the settings of a notifier from it.

    One connection for every notifier read while it is open, so use it in the
    thread that opened it. What it gives returns None for a notifier that was
    deleted, and for an id that is another owner's notifier, and raises
    ``sqlite3.Error`` or ``StoreCorruptError`` for one that cannot be read.

    Raises:
        sqlite3.Error: When the console db cannot be opened.
    """
    with connect_console_db() as conn:
        def read_settings(owner_id: OwnerId, notifier_id: str) -> StoredNotifierSettings | None:
            row = OwnedNotifiers(conn, owner_id).get_notifier(notifier_id)
            if row is None:
                return None
            record = record_from_row(row)
            return StoredNotifierSettings(
                trade_queue_settings=record.trade_queue_settings,
                turned_on_at=record.turned_on_at,
            )

        yield read_settings
