"""The notifier a waiting trade is owed to, as it is stored now.

Read afresh for every part, so a notifier that its owner corrected, paused,
moved to other relays or deleted is used as it is at that moment.
"""

from collections.abc import Callable
from dataclasses import dataclass

from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.notifiers import OwnedNotifiers
from relay_core.notifier.base import BaseNotifier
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
