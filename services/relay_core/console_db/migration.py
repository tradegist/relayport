"""Making the console db from a file without a schema version.

Such a file is named ``console.db`` and holds notifiers that belong to
nobody. At startup, before anything else opens the console db:

1. ``copy_legacy_console_db`` copies it into the console db and brings the
   copy to the current schema. Its notifiers wait in a ``legacy_notifiers``
   table, because the admin who will own them may not exist yet.
2. The caller creates or updates the admin (``console.auth.users``).
3. ``adopt_legacy_notifiers`` gives the waiting notifiers to the admin and
   drops that table.

Each step is one transaction and is safe to run again, so a start that was
interrupted is finished by the next one. The legacy file is opened
read-only and stays as it is.
"""

import sqlite3
from pathlib import Path

from relay_core.owner_id import OwnerId
from relay_core.versioned_db import copy_legacy_db, drop_tables_except

from .connection import GLOBAL_TABLES, OWNED_TABLES, SCHEMA_VERSION, create_schema
from .settings import get_console_db_path, get_legacy_console_db_path

_LEGACY_NOTIFIERS_TABLE = "legacy_notifiers"

# The columns a notifier has in a file without a schema version: all those
# of the current table but ``owner_id``.
_LEGACY_NOTIFIER_COLUMNS = (
    "id, type, name, enabled, relays, settings, secrets, created_at, updated_at"
)


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _upgrade_legacy_copy(conn: sqlite3.Connection) -> None:
    """Bring a copied legacy file to the current schema. Does not commit."""
    # Sessions keyed on a fingerprint of one shared password belong to no
    # user: the table is dropped, which ends them.
    if "password_fp" in _column_names(conn, "sessions"):
        conn.execute("DROP TABLE sessions")
    # Notifiers without an owner are set aside until one is known.
    if _column_names(conn, "notifiers"):
        conn.execute(f"ALTER TABLE notifiers RENAME TO {_LEGACY_NOTIFIERS_TABLE}")
    create_schema(conn)
    drop_tables_except(conn, OWNED_TABLES | GLOBAL_TABLES | {_LEGACY_NOTIFIERS_TABLE})


def copy_legacy_console_db(db_path: str | None = None) -> bool:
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
        upgrade=_upgrade_legacy_copy,
    )


def adopt_legacy_notifiers(conn: sqlite3.Connection, owner_id: OwnerId) -> int:
    """Give the notifiers set aside by the copy to *owner_id*.

    One transaction: the rows are inserted with their owner and the table
    they waited in is dropped. Returns how many were adopted, 0 when none
    were waiting.
    """
    if not _column_names(conn, _LEGACY_NOTIFIERS_TABLE):
        return 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Another process may have adopted them while this one waited.
        if not _column_names(conn, _LEGACY_NOTIFIERS_TABLE):
            conn.rollback()
            return 0
        cursor = conn.execute(
            f"INSERT INTO notifiers (owner_id, {_LEGACY_NOTIFIER_COLUMNS})"
            f" SELECT ?, {_LEGACY_NOTIFIER_COLUMNS} FROM {_LEGACY_NOTIFIERS_TABLE}",
            (owner_id,),
        )
        conn.execute(f"DROP TABLE {_LEGACY_NOTIFIERS_TABLE}")
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return cursor.rowcount
