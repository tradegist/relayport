"""Bringing a console db of an earlier build to the current schema.

At startup, before anything else opens the console db:

1. ``copy_legacy_console_db`` copies a file without a schema version, named
   ``console.db``, into the console db and brings the copy to the current
   schema. Its notifiers belong to nobody: they wait in a
   ``legacy_notifiers`` table, because the admin who will own them may not
   exist yet.
2. ``console_db_upgrade_steps`` brings a file of version 1, which holds
   notifier settings and secrets in plaintext, to version 2.
3. The caller creates or updates the admin (``console.auth.users``).
4. ``adopt_legacy_notifiers`` gives the waiting notifiers to the admin and
   drops that table.

Each step is one transaction and is safe to run again, so a start that was
interrupted is finished by the next one. The legacy file is opened
read-only and is not changed. Nothing in plaintext is left in the console
db: what a step replaced is removed from the file.
"""

import functools
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.stored_value import StoredValueError, decrypt_value, encrypt_value
from relay_core.markers import write_marker
from relay_core.owner_id import OwnerId
from relay_core.versioned_db import (
    UpgradeStep,
    column_names,
    copy_legacy_db,
    drop_tables_except,
)

from .all_owners import (
    LEGACY_NOTIFIERS_TABLE,
    encrypt_notifiers_of_all_owners,
    legacy_notifier_value_place,
)
from .connection import (
    GLOBAL_TABLES,
    MARKERS_TABLE,
    OWNED_TABLES,
    SCHEMA_VERSION,
    create_schema,
)
from .notifiers import EncryptedColumn, StoreCorruptError, notifier_value_place
from .settings import get_console_db_path, get_legacy_console_db_path

# Names the key the console db is encrypted with, so that a start with
# another key is refused even when no notifier is stored.
KEY_ID_MARKER = "encryption_key_id"

# Set in a console db made from a legacy file, until that file is deleted.
LEGACY_FILE_COPIED_MARKER = "legacy_file_copied"

# The columns a notifier has in a file without a schema version that are
# copied as they are: all those of the current table but ``owner_id`` and
# the encrypted ones.
_COPIED_NOTIFIER_COLUMNS = "id, type, name, enabled, relays, created_at, updated_at"


def _encrypt_plaintext_values(keys: EncryptionKeys, conn: sqlite3.Connection) -> None:
    """Encrypt every notifier value and name the key. Does not commit."""
    encrypt_notifiers_of_all_owners(conn, keys, accepts_plaintext=True)
    write_marker(conn, MARKERS_TABLE, KEY_ID_MARKER, keys.current.key_id)


def console_db_upgrade_steps(keys: EncryptionKeys) -> Mapping[int, UpgradeStep]:
    """Return the steps the startup code opens the console db with."""
    return {1: functools.partial(_encrypt_plaintext_values, keys)}


def _upgrade_legacy_copy(keys: EncryptionKeys, conn: sqlite3.Connection) -> None:
    """Bring a copied legacy file to the current schema. Does not commit."""
    # Sessions keyed on a fingerprint of one shared password belong to no
    # user: the table is dropped, which ends them.
    if "password_fp" in column_names(conn, "sessions"):
        conn.execute("DROP TABLE sessions")
    # Notifiers without an owner are set aside until one is known.
    if column_names(conn, "notifiers"):
        conn.execute(f"ALTER TABLE notifiers RENAME TO {LEGACY_NOTIFIERS_TABLE}")
    create_schema(conn)
    drop_tables_except(conn, OWNED_TABLES | GLOBAL_TABLES | {LEGACY_NOTIFIERS_TABLE})
    _encrypt_plaintext_values(keys, conn)
    write_marker(conn, MARKERS_TABLE, LEGACY_FILE_COPIED_MARKER, "1")


def copy_legacy_console_db(keys: EncryptionKeys, db_path: str | None = None) -> bool:
    """Make the console db from the legacy file next to it, if there is one.

    Does nothing when the console db exists or when there is no legacy
    file. Returns True when this call made the console db.

    Blocking (SQLite) — call once at startup, before anything opens the
    console db.
    """
    return copy_legacy_db(
        legacy_path=get_legacy_console_db_path(db_path),
        new_path=Path(db_path or get_console_db_path()),
        schema_version=SCHEMA_VERSION,
        upgrade=functools.partial(_upgrade_legacy_copy, keys),
    )


def adopt_legacy_notifiers(
    conn: sqlite3.Connection, owner_id: OwnerId, keys: EncryptionKeys,
) -> int:
    """Give the notifiers set aside by the copy to *owner_id*.

    One transaction: the rows are inserted with their owner, their values
    encrypted for it, and the table they waited in is dropped. Returns how
    many were adopted, 0 when none were waiting.

    Raises:
        StoreCorruptError: When a waiting value cannot be read.
    """
    if not column_names(conn, LEGACY_NOTIFIERS_TABLE):
        return 0

    def encrypt_for_owner(column: EncryptedColumn, notifier_id: str, stored: str) -> str:
        try:
            value = decrypt_value(stored, legacy_notifier_value_place(column, notifier_id), keys)
        except StoredValueError as exc:
            raise StoreCorruptError(
                f"Notifier {notifier_id}: stored {column} cannot be read: {exc}"
            ) from None
        return encrypt_value(
            value, notifier_value_place(column, owner_id, notifier_id), keys.current,
        )

    conn.execute("BEGIN IMMEDIATE")
    try:
        # Another process may have adopted them while this one waited.
        if not column_names(conn, LEGACY_NOTIFIERS_TABLE):
            conn.rollback()
            return 0
        waiting = conn.execute(
            f"SELECT id, settings, secrets FROM {LEGACY_NOTIFIERS_TABLE} ORDER BY rowid",
        ).fetchall()
        for notifier_id, settings, secrets in waiting:
            conn.execute(
                f"INSERT INTO notifiers (owner_id, settings, secrets, {_COPIED_NOTIFIER_COLUMNS})"
                f" SELECT ?, ?, ?, {_COPIED_NOTIFIER_COLUMNS} FROM {LEGACY_NOTIFIERS_TABLE}"
                " WHERE id = ?",
                (
                    owner_id,
                    encrypt_for_owner("settings", notifier_id, settings),
                    encrypt_for_owner("secrets", notifier_id, secrets),
                    notifier_id,
                ),
            )
        conn.execute(f"DROP TABLE {LEGACY_NOTIFIERS_TABLE}")
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return len(waiting)
