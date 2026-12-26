"""Deliveries db — the jobs that go through every owner's rows.

The delivery retry worker and the startup code use this module. Its
functions find or prune rows whoever owns them, and change which key a
payload is encrypted with; none changes what a row says. What is then done
with a row goes through an ``OwnedDeliveries`` bound to that row's owner
(``DueRetry.owner_id``), which is also what decrypts its payload for use.

Code that serves a user must not import this module: nothing in
``relay_core.console`` does, and a test keeps it so.
"""

import sqlite3
from dataclasses import dataclass

from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.stored_value import DamagedValueError, find_key_id, to_current_key
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import column_names

from .store import DeliveryKey, payload_place


@dataclass(frozen=True, slots=True)
class DueRetry:
    """A ``retrying`` row whose next attempt is due.

    Without its payload, which is read for the row's owner
    (``OwnedDeliveries.get_retry_payload``): one that cannot be read then
    holds back no other row.
    """

    # Whose row it is: the owner of the relay that sent the payload.
    owner_id: OwnerId
    key: DeliveryKey
    notifier_name: str
    # Retries the delivery retry worker already made (the first send is not one).
    retry_count: int
    # True when the retry was queued while DEBUG_WEBHOOK_PATH sent every
    # webhook to the debug inbox.
    has_debug_override: bool


def list_due_retries_of_all_owners(conn: sqlite3.Connection, now: int) -> list[DueRetry]:
    """Return every owner's ``retrying`` rows whose next attempt is due, oldest first."""
    cursor = conn.execute(
        "SELECT owner_id, relay_id, delivery_id, notifier_id, notifier_name,"
        "  retry_count, has_debug_override"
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
            has_debug_override=bool(has_debug_override),
        )
        for (
            owner_id, relay_id, delivery_id, notifier_id, notifier_name,
            retry_count, has_debug_override,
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


# ── Encryption, at startup only ──────────────────────────────────────


@dataclass(frozen=True, slots=True)
class UnreadableRetry:
    """A ``retrying`` row whose stored payload can never be read."""

    owner_id: OwnerId
    key: DeliveryKey
    notifier_name: str


@dataclass(frozen=True, slots=True)
class PayloadEncryptionResult:
    """What ``encrypt_payloads_of_all_owners`` did."""

    written_count: int
    # Left as they are. The caller ends each one for its owner.
    unreadable: list[UnreadableRetry]


def find_payload_key_ids_of_all_owners(conn: sqlite3.Connection) -> set[str]:
    """Return the id of every key that a stored payload names.

    Reads a file of any version, also one without a deliveries table.
    """
    if "payload" not in column_names(conn, "deliveries"):
        return set()
    key_ids = {
        find_key_id(stored)
        for (stored,) in conn.execute("SELECT payload FROM deliveries WHERE payload IS NOT NULL")
    }
    return {key_id for key_id in key_ids if key_id is not None}


def encrypt_payloads_of_all_owners(
    conn: sqlite3.Connection, keys: EncryptionKeys, *, accepts_plaintext: bool,
) -> PayloadEncryptionResult:
    """Bring every stored payload to the current key. Does not commit.

    A payload already encrypted with it is decrypted as a check and left as
    it is. *accepts_plaintext* is for a file from before payloads were
    encrypted. A payload on a row that owes no delivery is dropped: only a
    ``retrying`` row has a use for one.

    Raises:
        UnknownKeyError: When a payload names a key that is not in *keys*.
            The start checks for this before it writes anything.
    """
    written_count = conn.execute(
        "UPDATE deliveries SET payload = NULL"
        " WHERE state != 'retrying' AND payload IS NOT NULL",
    ).rowcount
    unreadable: list[UnreadableRetry] = []
    for row_id, owner_id, relay_id, delivery_id, notifier_id, notifier_name, stored in (
        conn.execute(
            "SELECT rowid, owner_id, relay_id, delivery_id, notifier_id, notifier_name,"
            "  payload FROM deliveries WHERE payload IS NOT NULL",
        ).fetchall()
    ):
        key = DeliveryKey(
            relay_id=RelayId(relay_id), delivery_id=delivery_id, notifier_id=notifier_id,
        )
        try:
            encrypted = to_current_key(
                stored, payload_place(OwnerId(owner_id), key), keys,
                accepts_plaintext=accepts_plaintext,
            )
        except DamagedValueError:
            unreadable.append(UnreadableRetry(OwnerId(owner_id), key, notifier_name))
            continue
        if encrypted != stored:
            conn.execute(
                "UPDATE deliveries SET payload = ? WHERE rowid = ?", (encrypted, row_id),
            )
            written_count += 1
    return PayloadEncryptionResult(written_count, unreadable)
