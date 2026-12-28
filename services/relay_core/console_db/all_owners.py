"""Console db — the encryption jobs that go through every owner's notifiers.

Startup code only. These functions change which key a stored value is
encrypted with, never what a notifier says. Each value is encrypted for its
own row and owner.

Code that serves a user must not import this module: nothing in
``relay_core.console`` does, and a test keeps it so.
"""

import sqlite3

from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.stored_value import (
    StoredValueError,
    find_key_id,
    to_current_key,
)
from relay_core.owner_id import OwnerId
from relay_core.versioned_db import column_names

from .notifiers import (
    ENCRYPTED_COLUMNS,
    StoreCorruptError,
    notifier_value_place,
)

_NOTIFIERS_TABLE = "legacy_notifiers"

_NOTIFIERS_TABLE = "notifiers"


def find_notifier_key_ids_of_all_owners(conn: sqlite3.Connection) -> set[str]:
    """Return the id of every key that a stored notifier value names.

    Reads a file of any version, also one without a notifiers table.
    """
    key_ids: set[str] = set()
    for column in ENCRYPTED_COLUMNS:
        if column not in column_names(conn, _NOTIFIERS_TABLE):
            continue
        for (stored,) in conn.execute(f"SELECT {column} FROM {_NOTIFIERS_TABLE}"):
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
    for column in ENCRYPTED_COLUMNS:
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
