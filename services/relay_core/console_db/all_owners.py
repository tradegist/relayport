"""Console db — the jobs that go through the rows of every owner.

Startup and background code only. The encryption jobs change which key a
stored value is encrypted with, never what it says. Each value is encrypted
for its own row and owner.

Code that serves a user must not import this module: nothing in
``relay_core.console`` does, and a test keeps it so.
"""

import sqlite3
from dataclasses import dataclass

from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.stored_value import (
    DamagedValueError,
    StoredValueError,
    decrypt_value,
    find_key_id,
    to_current_key,
)
from relay_core.owner_id import OwnerId
from relay_core.versioned_db import column_names

from . import google_connections, notifiers
from .google_connections import (
    GOOGLE_CONNECTIONS_TABLE,
    google_connection_value_place,
    hash_google_account_id,
)
from .notifiers import StoreCorruptError, notifier_value_place

_NOTIFIERS_TABLE = "notifiers"

# Every encrypted column of the console db, by table.
ENCRYPTED_COLUMNS_BY_TABLE: dict[str, tuple[str, ...]] = {
    _NOTIFIERS_TABLE: notifiers.ENCRYPTED_COLUMNS,
    GOOGLE_CONNECTIONS_TABLE: google_connections.ENCRYPTED_COLUMNS,
}


def find_key_ids_of_all_owners(conn: sqlite3.Connection) -> set[str]:
    """Return the id of every key that an encrypted value names.

    Reads a file of any version, also one that lacks some of the tables.
    """
    key_ids: set[str] = set()
    for table, columns in ENCRYPTED_COLUMNS_BY_TABLE.items():
        for column in columns:
            if column not in column_names(conn, table):
                continue
            for (stored,) in conn.execute(f"SELECT {column} FROM {table}"):
                key_id = find_key_id(stored)
                if key_id is not None:
                    key_ids.add(key_id)
    return key_ids


def encrypt_notifiers_of_all_owners(conn: sqlite3.Connection, keys: EncryptionKeys) -> int:
    """Bring every stored notifier value to the current key. Does not commit.

    A value already encrypted with it is decrypted as a check and left as
    it is. Returns how many values were written.

    Raises:
        StoreCorruptError: When a value cannot be read. It names the row.
    """
    written_count = 0
    for column in notifiers.ENCRYPTED_COLUMNS:
        for notifier_id, owner_id, stored in conn.execute(
            f"SELECT id, owner_id, {column} FROM {_NOTIFIERS_TABLE}",
        ).fetchall():
            place = notifier_value_place(column, OwnerId(owner_id), notifier_id)
            try:
                encrypted = to_current_key(stored, place, keys)
            except StoredValueError as exc:
                raise StoreCorruptError(
                    f"Notifier {notifier_id}: stored {column} cannot be read: {exc}"
                ) from None
            if encrypted != stored:
                conn.execute(
                    f"UPDATE {_NOTIFIERS_TABLE} SET {column} = ? WHERE id = ?",
                    (encrypted, notifier_id),
                )
                written_count += 1
    return written_count


@dataclass(frozen=True, slots=True)
class EncryptedGoogleConnections:
    """What ``encrypt_google_connections_of_all_owners`` did."""

    # Rows that were written with the current key.
    written_count: int
    # Ids of the rows that could not be read. They were deleted.
    deleted_ids: list[str]


def encrypt_google_connections_of_all_owners(
    conn: sqlite3.Connection, keys: EncryptionKeys,
) -> EncryptedGoogleConnections:
    """Bring every Google connection to the current key. Does not commit.

    The hash of the account id is made with a key of its own derived from
    the same key file, so it changes with it. A row that cannot be read is
    deleted: its user can sign in again, and the others must not wait.
    """
    written_count = 0
    deleted_ids: list[str] = []
    for connection_id, owner_id, stored_hash, *stored_values in conn.execute(
        f"SELECT id, owner_id, google_account_hash, {', '.join(google_connections.ENCRYPTED_COLUMNS)}"
        f" FROM {GOOGLE_CONNECTIONS_TABLE}",
    ).fetchall():
        places = {
            column: google_connection_value_place(column, OwnerId(owner_id), connection_id)
            for column in google_connections.ENCRYPTED_COLUMNS
        }
        stored = dict(zip(places, stored_values, strict=True))
        try:
            encrypted = {
                column: to_current_key(stored[column], place, keys)
                for column, place in places.items()
            }
            account_id = decrypt_value(
                stored["google_account_id"], places["google_account_id"], keys,
            )
        except DamagedValueError:
            conn.execute(
                f"DELETE FROM {GOOGLE_CONNECTIONS_TABLE} WHERE id = ?", (connection_id,),
            )
            deleted_ids.append(connection_id)
            continue
        account_hash = hash_google_account_id(account_id, keys.current)
        if encrypted == stored and account_hash == stored_hash:
            continue
        assignments = ", ".join(f"{column} = ?" for column in encrypted)
        conn.execute(
            f"UPDATE {GOOGLE_CONNECTIONS_TABLE} SET google_account_hash = ?, {assignments}"
            " WHERE id = ?",
            (account_hash, *encrypted.values(), connection_id),
        )
        written_count += 1
    return EncryptedGoogleConnections(written_count, deleted_ids)


def list_quiet_google_connections_of_all_owners(
    conn: sqlite3.Connection, *, refreshed_before: int,
) -> list[tuple[OwnerId, str]]:
    """Return ``(owner, connection id)`` of the working connections that were
    not used since *refreshed_before*, the quietest first."""
    return [
        (OwnerId(owner_id), connection_id)
        for owner_id, connection_id in conn.execute(
            f"SELECT owner_id, id FROM {GOOGLE_CONNECTIONS_TABLE}"
            " WHERE ended_at IS NULL AND refreshed_at < ? ORDER BY refreshed_at",
            (refreshed_before,),
        )
    ]


def list_notifiers_paused_by_relayport_of_all_owners(
    conn: sqlite3.Connection,
) -> list[tuple[OwnerId, str]]:
    """Return ``(owner, notifier id)`` of every notifier that RelayPort paused."""
    return [
        (OwnerId(owner_id), notifier_id)
        for owner_id, notifier_id in conn.execute(
            f"SELECT owner_id, id FROM {_NOTIFIERS_TABLE}"
            " WHERE enabled = 0 AND paused_by_relayport_at IS NOT NULL"
            " ORDER BY paused_by_relayport_at",
        )
    ]


def list_owners_with_enabled_notifier(
    conn: sqlite3.Connection, notifier_type: str,
) -> frozenset[OwnerId]:
    """Return the owners who have at least one enabled notifier of a type."""
    return frozenset(
        OwnerId(owner_id) for (owner_id,) in conn.execute(
            f"SELECT DISTINCT owner_id FROM {_NOTIFIERS_TABLE}"
            " WHERE type = ? AND enabled = 1",
            (notifier_type,),
        )
    )


def list_owners_of_google_account(
    conn: sqlite3.Connection, google_account_hash: str,
) -> frozenset[OwnerId]:
    """Return the owners who connected a Google account and whose access still works.

    For the limits on what is sent to Google only. The answer never reaches a user.
    """
    return frozenset(
        OwnerId(owner_id) for (owner_id,) in conn.execute(
            f"SELECT DISTINCT owner_id FROM {GOOGLE_CONNECTIONS_TABLE}"
            " WHERE google_account_hash = ? AND ended_at IS NULL",
            (google_account_hash,),
        )
    )
