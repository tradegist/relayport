"""Bringing a deliveries db of an earlier build to the current schema.

At startup, before anything else opens the deliveries db:

* ``migrate_legacy_deliveries_db`` copies a file without a schema version,
  named ``deliveries.db``, into the deliveries db. Its rows belong to
  nobody and are keyed without the relay: every row is given to one owner,
  the admin.
* ``deliveries_db_upgrade_steps`` brings a file of version 1, which holds
  payloads in plaintext, to version 2.

The copy is published complete or not at all, and the upgrade is stamped
last, so a start that was interrupted is simply done again by the next one.
The legacy file is opened read-only and is not changed. Nothing in
plaintext is left in the deliveries db: what a step replaced is removed
from the file.
"""

import functools
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from relay_core.encryption.keys import EncryptionKeys
from relay_core.markers import write_marker
from relay_core.owner_id import OwnerId
from relay_core.versioned_db import (
    UpgradeStep,
    column_names,
    copy_legacy_db,
    drop_tables_except,
)

from .all_owners import encrypt_payloads_of_all_owners
from .settings import get_deliveries_db_path, get_legacy_deliveries_db_path
from .store import (
    GLOBAL_TABLES,
    MARKERS_TABLE,
    OWNED_TABLES,
    SCHEMA_VERSION,
    create_schema,
)

# Set in a deliveries db made from a legacy file, until that file is deleted.
LEGACY_FILE_COPIED_MARKER = "legacy_file_copied"

_LEGACY_TABLE = "legacy_deliveries"

# Columns a legacy table always has, under the name they have today. The
# relay is the ``relay`` column there.
_COPIED_COLUMNS = (
    "delivery_id, notifier_id, notifier_name, state, attempts, retry_count,"
    " last_error, payload, created_at, updated_at, next_attempt_at"
)
# Columns some legacy tables lack. A row without one never had it set.
_LATER_COLUMNS = ("is_resent_by_engine", "has_debug_override")


def _add_markers_and_encrypt(keys: EncryptionKeys, conn: sqlite3.Connection) -> None:
    """Bring a file of version 1 to version 2. Does not commit.

    An encrypted payload that cannot be read is left as it is: the start
    goes through the payloads again and ends such a row.
    """
    create_schema(conn)
    encrypt_payloads_of_all_owners(conn, keys, accepts_plaintext=True)


def deliveries_db_upgrade_steps(keys: EncryptionKeys) -> Mapping[int, UpgradeStep]:
    """Return the steps the startup code opens the deliveries db with."""
    return {1: functools.partial(_add_markers_and_encrypt, keys)}


def _give_rows_to_owner(owner_id: OwnerId, conn: sqlite3.Connection) -> None:
    """Rebuild a copied legacy table with an owner on every row. Does not commit."""
    legacy_columns = column_names(conn, "deliveries")
    if not legacy_columns:
        create_schema(conn)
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


def _upgrade_legacy_copy(
    owner_id: OwnerId, keys: EncryptionKeys, conn: sqlite3.Connection,
) -> None:
    """Bring a copied legacy file to the current schema. Does not commit."""
    _give_rows_to_owner(owner_id, conn)
    drop_tables_except(conn, OWNED_TABLES | GLOBAL_TABLES)
    encrypt_payloads_of_all_owners(conn, keys, accepts_plaintext=True)
    write_marker(conn, MARKERS_TABLE, LEGACY_FILE_COPIED_MARKER, "1")


def migrate_legacy_deliveries_db(
    owner_id: OwnerId, keys: EncryptionKeys, db_path: str | None = None,
) -> bool:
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
        upgrade=functools.partial(_upgrade_legacy_copy, owner_id, keys),
    )
