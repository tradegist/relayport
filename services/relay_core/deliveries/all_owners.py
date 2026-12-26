"""Deliveries db — the jobs that go through every owner's rows.

Only the delivery retry worker uses this module. Each function here finds
or prunes rows whoever owns them; it never changes what a row says. What
is then done with a row goes through an ``OwnedDeliveries`` bound to that
row's owner (``DueRetry.owner_id``).

Code that serves a user must not import this module: nothing in
``relay_core.console`` does, and a test keeps it so.
"""

import sqlite3
from dataclasses import dataclass

from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

from .store import DeliveryKey


@dataclass(frozen=True, slots=True)
class DueRetry:
    """A ``retrying`` row whose next attempt is due."""

    # Whose row it is: the owner of the relay that sent the payload.
    owner_id: OwnerId
    key: DeliveryKey
    notifier_name: str
    # Retries the delivery retry worker already made (the first send is not one).
    retry_count: int
    payload_json: str
    # True when the retry was queued while DEBUG_WEBHOOK_PATH sent every
    # webhook to the debug inbox.
    has_debug_override: bool


def list_due_retries_of_all_owners(conn: sqlite3.Connection, now: int) -> list[DueRetry]:
    """Return every owner's ``retrying`` rows whose next attempt is due, oldest first."""
    cursor = conn.execute(
        "SELECT owner_id, relay_id, delivery_id, notifier_id, notifier_name,"
        "  retry_count, payload, has_debug_override"
        " FROM deliveries"
        " WHERE state = 'retrying' AND next_attempt_at <= ? AND payload IS NOT NULL"
        " ORDER BY created_at, rowid",
        (now,),
    )
    return [
        DueRetry(
            owner_id=OwnerId(owner_id),
            key=DeliveryKey(
                relay_id=RelayId(relay_id), delivery_id=delivery_id, notifier_id=notifier_id,
            ),
            notifier_name=notifier_name,
            retry_count=retry_count,
            payload_json=payload,
            has_debug_override=bool(has_debug_override),
        )
        for (
            owner_id, relay_id, delivery_id, notifier_id, notifier_name,
            retry_count, payload, has_debug_override,
        ) in cursor
    ]


def prune_deliveries_of_all_owners(conn: sqlite3.Connection, *, days: int, now: int) -> int:
    """Delete every owner's rows not updated for *days*. Returns how many.

    A ``retrying`` row is never deleted: it still owes a delivery, and it
    becomes ``delivered`` or ``failed`` first.
    """
    cursor = conn.execute(
        "DELETE FROM deliveries WHERE updated_at < ? AND state != 'retrying'",
        (now - days * 86400,),
    )
    conn.commit()
    return cursor.rowcount
