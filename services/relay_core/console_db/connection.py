"""Opening the console db file and creating its tables.

One SQLite file (``CONSOLE_DB_PATH``, on the ``relay-config`` named volume so
it survives deploys). Each table has its own module in this package, which
holds its ``CREATE TABLE`` and every statement that reads or writes it; this
module opens the file and has each of them create its table.

A new table adds its module and one call in ``init_db``.

The file is created owner-only: it holds notifier secrets in plaintext.

Threading: a ``sqlite3.Connection`` is never shared across threads. Every
caller opens its own connection inside the thread that uses it (see
``connect()``) and closes it when done. Every write commits explicitly.
"""

import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from .notifiers import create_notifiers_table
from .sessions import create_sessions_table
from .settings import get_console_db_path
from .users import create_users_table


def init_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open (or create) the config store and return a connection.

    Called on every connection open, so the steady state must stay cheap:
    ``CREATE TABLE IF NOT EXISTS`` is a no-op once the tables exist, and a
    migration must follow the PRAGMA-gated, race-safe pattern used by
    ``relay_core.dedup.init_db``.
    """
    path = Path(db_path or get_console_db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create the file owner-only before SQLite opens it: it holds secrets.
    # SQLite gives its -wal / -shm side files the main file's permissions.
    path.touch(mode=0o600, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    # Key/value markers that belong to no table of their own.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS console_meta ("
        "  key TEXT PRIMARY KEY,"
        "  value TEXT NOT NULL"
        ")"
    )
    create_notifiers_table(conn)
    create_users_table(conn)
    create_sessions_table(conn)
    conn.commit()
    return conn


@contextlib.contextmanager
def connect(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Open a connection for the current thread and close it afterwards."""
    conn = init_db(db_path)
    try:
        yield conn
    finally:
        conn.close()
