"""The web console's config store file — opening it and creating its tables.

One SQLite file (``CONSOLE_DB_PATH``, on the ``relay-config`` named volume so
it survives deploys) holds what the console stores. Each feature owns its
tables and the SQL that reads and writes them, in its own ``store`` module;
this module only opens the file and has each feature create its tables:

    auth.store       users, sessions
    notifiers.store  notifiers, and the env-import marker in console_meta

A new feature adds its ``store`` module and one call in ``init_db``.

The file is created owner-only: it holds notifier secrets in plaintext.

Threading: a ``sqlite3.Connection`` is never shared across threads. Every
caller opens its own connection inside the thread that uses it (see
``connect()``) and closes it when done. Every write commits explicitly.
"""

import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from .auth.store import create_auth_tables
from .notifiers.store import create_notifier_tables
from .settings import get_console_db_path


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
    create_notifier_tables(conn)
    create_auth_tables(conn)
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
