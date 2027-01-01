"""Opening the console db file and creating its tables.

One SQLite file (``CONSOLE_DB_PATH``, on the ``relay-config`` named volume so
it survives deploys). Each table has its own module in this package, which
holds its ``CREATE TABLE`` and every statement that reads or writes it; this
module opens the file and has each of them create its table.

The file carries a schema version (see ``relay_core.versioned_db``): a file
with another version is refused. A new table, column or index means a new
``SCHEMA_VERSION``; a new table also adds its module, one call in
``create_schema`` and an entry in ``OWNED_TABLES`` or ``GLOBAL_TABLES``.

Notifier settings and secrets are stored encrypted (``notifiers.py``), like
the tokens and identity of a Google account (``google_connections.py``), and
the file is created owner-only.

Threading: a ``sqlite3.Connection`` is never shared across threads. Every
caller gets one with ``connect()`` inside the thread that uses it. The steps
of one piece of work in one thread can use the same one
(``share_console_db_connection``). Every write commits explicitly.
"""

import sqlite3
from contextlib import AbstractContextManager
from pathlib import Path

from relay_core.markers import create_markers_table
from relay_core.versioned_db import VersionedDbConnections, open_versioned_db

from .google_connections import create_google_connections_table
from .notifiers import create_notifiers_table
from .sessions import create_sessions_table
from .settings import get_console_db_path
from .users import create_users_table

SCHEMA_VERSION = 5

FILE_DESCRIPTION = "The console db"

# Key/value markers that belong to no table of their own.
MARKERS_TABLE = "console_meta"

# The marker that names the key the console db is encrypted with, so that a
# start with another key is refused even when nothing encrypted is stored.
KEY_ID_MARKER = "encryption_key_id"

# Every table is one or the other. A table whose rows belong to a user has
# an ``owner_id`` column and is read and written through a store object
# bound to one owner (such as ``notifiers.OwnedNotifiers``).
OWNED_TABLES = frozenset({"notifiers", "google_connections"})
# Not owned: the users themselves, their sessions (keyed on ``user_id``),
# and the key/value markers of the deployment.
GLOBAL_TABLES = frozenset({MARKERS_TABLE, "users", "sessions"})


def create_schema(conn: sqlite3.Connection) -> None:
    """Create every table that is missing. Does not commit."""
    create_markers_table(conn, MARKERS_TABLE)
    create_notifiers_table(conn)
    create_google_connections_table(conn)
    create_users_table(conn)
    create_sessions_table(conn)


def init_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open (or create) the console db and return a connection.

    Called on every connection open: the steady state is one read of the
    file's schema version.

    Raises:
        SchemaVersionError: When the file has another schema version.
    """
    return open_versioned_db(
        Path(db_path or get_console_db_path()),
        schema_version=SCHEMA_VERSION,
        create_schema=create_schema,
        file_description=FILE_DESCRIPTION,
    )


_CONNECTIONS = VersionedDbConnections(init_db, get_console_db_path)


def connect(db_path: str | None = None) -> AbstractContextManager[sqlite3.Connection]:
    """Give the current thread a connection for the length of a ``with`` block.

    One of its own, closed at the end of the block, or the one the thread
    shares (see ``share_console_db_connection``).
    """
    return _CONNECTIONS.connect(db_path)


def share_console_db_connection() -> AbstractContextManager[None]:
    """Have every ``connect()`` of this thread use one connection during a ``with`` block.

    Only for blocking code, never around an ``await``: see
    ``VersionedDbConnections.share_in_thread``.
    """
    return _CONNECTIONS.share_in_thread()
