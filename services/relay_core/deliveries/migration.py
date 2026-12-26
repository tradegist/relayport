"""Making the deliveries db from a file without a schema version.

Such a file is named ``deliveries.db``. Its rows belong to nobody and are
keyed without the relay. At startup, before anything else opens the
deliveries db, ``migrate_legacy_deliveries_db`` copies it into the
deliveries db with every row given to one owner, the admin.

The copy is published complete or not at all, so a start that was
interrupted is simply done again by the next one. The legacy file is
opened read-only and stays as it is.
"""

import functools
import sqlite3
from pathlib import Path

from relay_core.owner_id import OwnerId
from relay_core.versioned_db import copy_legacy_db, drop_tables_except

from .settings import get_deliveries_db_path, get_legacy_deliveries_db_path
from .store import GLOBAL_TABLES, OWNED_TABLES, SCHEMA_VERSION, create_schema

_LEGACY_TABLE = "legacy_deliveries"

# Columns a legacy table always has, under the name they have today. The
# relay is the ``relay`` column there.
_COPIED_COLUMNS = (
    "delivery_id, notifier_id, notifier_name, state, attempts, retry_count,"
    " last_error, payload, created_at, updated_at, next_attempt_at"
)
# Columns some legacy tables lack. A row without one never had it set.
_LATER_COLUMNS = ("is_resent_by_engine", "has_debug_override")


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _give_rows_to_owner(owner_id: OwnerId, conn: sqlite3.Connection) -> None:
    """Rebuild a copied legacy table with an owner on every row. Does not commit."""
    legacy_columns = _column_names(conn, "deliveries")
    if not legacy_columns:
        create_schema(conn)
        drop_tables_except(conn, OWNED_TABLES | GLOBAL_TABLES)
        return
    conn.execute(f"ALTER TABLE deliveries RENAME TO {_LEGACY_TABLE}")
    # An index keeps its name when its table is renamed, and the new table
    # needs those names.
    conn.execute("DROP INDEX IF EXISTS deliveries_by_state")
    conn.execute("DROP INDEX IF EXISTS deliveries_by_notifier")
    create_schema(conn)
    later_values = ", ".join(
        column if column in legacy_columns else "0" for column in _LATER_COLUMNS
    )
    conn.execute(
        f"INSERT INTO deliveries (owner_id, relay_id, {_COPIED_COLUMNS},"
        f" {', '.join(_LATER_COLUMNS)})"
        f" SELECT ?, relay, {_COPIED_COLUMNS}, {later_values} FROM {_LEGACY_TABLE}",
        (owner_id,),
    )
    conn.execute(f"DROP TABLE {_LEGACY_TABLE}")
    drop_tables_except(conn, OWNED_TABLES | GLOBAL_TABLES)


def migrate_legacy_deliveries_db(owner_id: OwnerId, db_path: str | None = None) -> bool:
    """Make the deliveries db from the legacy file next to it, if there is one.

    Every row of the legacy file is given to *owner_id*. Does nothing when
    the deliveries db exists or when there is no legacy file. Returns True
    when this call made the deliveries db.

    Blocking (SQLite) — call once at startup, before anything opens the
    deliveries db.
    """
    return copy_legacy_db(
        legacy_path=get_legacy_deliveries_db_path(db_path),
        new_path=Path(db_path or get_deliveries_db_path()),
        schema_version=SCHEMA_VERSION,
        upgrade=functools.partial(_give_rows_to_owner, owner_id),
    )
