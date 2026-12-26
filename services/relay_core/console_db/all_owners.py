"""Console db — the encryption jobs that go through every owner's notifiers.

Startup code only. These functions change which key a stored value is
encrypted with, never what a notifier says. Each value is encrypted for its
own row and owner.

Code that serves a user must not import this module: nothing in
``relay_core.console`` does, and a test keeps it so.
"""

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field

from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.stored_value import (
    StoredValueError,
    StoredValuePlace,
    find_key_id,
    to_current_key,
)
from relay_core.owner_id import OwnerId
from relay_core.versioned_db import column_names

from .notifiers import (
    ENCRYPTED_COLUMNS,
    EncryptedColumn,
    StoreCorruptError,
    notifier_value_place,
)

# Notifiers copied from a legacy file wait here until their owner is known
# (``migration.py``).
LEGACY_NOTIFIERS_TABLE = "legacy_notifiers"

_NOTIFIERS_TABLE = "notifiers"


def legacy_notifier_value_place(column: EncryptedColumn, notifier_id: str) -> StoredValuePlace:
    """Where one value of a notifier that waits for its owner is stored."""
    return StoredValuePlace(
        table=LEGACY_NOTIFIERS_TABLE, column=column, owner_id=None, row_key=(notifier_id,),
    )


@dataclass(frozen=True, slots=True)
class _StoredNotifierValue:
    table: str
    column: EncryptedColumn
    notifier_id: str
    place: StoredValuePlace
    stored: str = field(repr=False)


def _list_values(conn: sqlite3.Connection) -> Iterator[_StoredNotifierValue]:
    for column in ENCRYPTED_COLUMNS:
        for notifier_id, owner_id, stored in conn.execute(
            f"SELECT id, owner_id, {column} FROM {_NOTIFIERS_TABLE}",
        ).fetchall():
            yield _StoredNotifierValue(
                _NOTIFIERS_TABLE, column, notifier_id,
                notifier_value_place(column, OwnerId(owner_id), notifier_id), stored,
            )
        if not column_names(conn, LEGACY_NOTIFIERS_TABLE):
            continue
        for notifier_id, stored in conn.execute(
            f"SELECT id, {column} FROM {LEGACY_NOTIFIERS_TABLE}",
        ).fetchall():
            yield _StoredNotifierValue(
                LEGACY_NOTIFIERS_TABLE, column, notifier_id,
                legacy_notifier_value_place(column, notifier_id), stored,
            )


def find_notifier_key_ids_of_all_owners(conn: sqlite3.Connection) -> set[str]:
    """Return the id of every key that a stored notifier value names.

    Reads a file of any version, also one without a notifiers table.
    """
    key_ids: set[str] = set()
    for table in (_NOTIFIERS_TABLE, LEGACY_NOTIFIERS_TABLE):
        for column in ENCRYPTED_COLUMNS:
            if column not in column_names(conn, table):
                continue
            for (stored,) in conn.execute(f"SELECT {column} FROM {table}"):
                key_id = find_key_id(stored)
                if key_id is not None:
                    key_ids.add(key_id)
    return key_ids


def encrypt_notifiers_of_all_owners(
    conn: sqlite3.Connection, keys: EncryptionKeys, *, accepts_plaintext: bool,
) -> int:
    """Bring every stored notifier value to the current key. Does not commit.

    A value already encrypted with it is decrypted as a check and left as
    it is. *accepts_plaintext* is for a file from before values were
    encrypted. Returns how many values were written.

    Raises:
        StoreCorruptError: When a value cannot be read. It names the row.
    """
    written_count = 0
    for value in _list_values(conn):
        try:
            encrypted = to_current_key(
                value.stored, value.place, keys, accepts_plaintext=accepts_plaintext,
            )
        except StoredValueError as exc:
            raise StoreCorruptError(
                f"Notifier {value.notifier_id}: stored {value.column} cannot be read: {exc}"
            ) from None
        if encrypted != value.stored:
            conn.execute(
                f"UPDATE {value.table} SET {value.column} = ? WHERE id = ?",
                (encrypted, value.notifier_id),
            )
            written_count += 1
    return written_count
