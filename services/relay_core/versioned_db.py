"""SQLite files that carry a schema version.

The console db and the deliveries db store their schema version in the
file (``PRAGMA user_version``). A file is opened only when its version is
the one this build reads. Any other file is refused, never upgraded and
never read with the wrong idea of what its rows mean.

SQLite leaves what was deleted or overwritten in the file and in its -wal
file. ``remove_deleted_content`` removes it from both.

Threading: a ``sqlite3.Connection`` is never shared across threads. Every
caller opens its own connection inside the thread that uses it.
"""

import contextlib
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path


class SchemaVersionError(Exception):
    """A database file does not have the schema version this build reads.

    The message names the kind of file and both versions, never its path.
    """


class DeletedContentError(Exception):
    """What was deleted or replaced may still be in a file.

    The message names the kind of file, never its path.
    """


def _read_schema_version(conn: sqlite3.Connection) -> int:
    version: int = conn.execute("PRAGMA user_version").fetchone()[0]
    return version


def _has_tables(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is not None


def _create_schema_if_empty(
    conn: sqlite3.Connection,
    schema_version: int,
    create_schema: Callable[[sqlite3.Connection], None],
) -> None:
    """Create the schema of an empty file and stamp its version.

    One transaction, taken with ``BEGIN IMMEDIATE``: of two connections
    that open the same new file, the second waits for the first and then
    finds the schema in place.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _read_schema_version(conn) == 0 and not _has_tables(conn):
            create_schema(conn)
            conn.execute(f"PRAGMA user_version = {schema_version}")
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def overwrite_deleted_content(conn: sqlite3.Connection) -> None:
    """Have SQLite overwrite with zeros what this connection deletes from now on."""
    conn.execute("PRAGMA secure_delete = ON")


def remove_deleted_content(conn: sqlite3.Connection, *, file_description: str) -> None:
    """Remove from the file and its -wal file what was deleted or replaced.

    The file is written again from its rows (``VACUUM``), and its -wal file
    is emptied. Call it after a commit, with no transaction open.

    Raises:
        DeletedContentError: When another connection is reading the file, so
            that the -wal file cannot be emptied.
    """
    overwrite_deleted_content(conn)
    conn.execute("VACUUM")
    is_busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    if is_busy:
        raise DeletedContentError(
            f"{file_description} is open in another process, so what was replaced in "
            "it cannot be removed. Stop the other process and start again"
        )


def open_versioned_db(
    path: Path,
    *,
    schema_version: int,
    create_schema: Callable[[sqlite3.Connection], None],
    file_description: str,
) -> sqlite3.Connection:
    """Open the file at *path*, creating it with *create_schema* when it is new.

    Called on every connection open, so the steady state is one read of the
    file's version. The file is created owner-only: it holds secrets or
    account data. SQLite gives its -wal / -shm side files the main file's
    permissions.

    *create_schema* must not commit. *file_description* names the file in
    an error ("The console db").

    Raises:
        SchemaVersionError: When the file holds another schema version, or
            tables without any version.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        found = _read_schema_version(conn)
        if found == 0 and not _has_tables(conn):
            _create_schema_if_empty(conn, schema_version, create_schema)
            found = _read_schema_version(conn)
        if found == 0:
            raise SchemaVersionError(
                f"{file_description} holds tables but no schema version, and this "
                f"RelayPort reads version {schema_version} only"
            )
        if found != schema_version:
            raise SchemaVersionError(
                f"{file_description} has schema version {found}, and this "
                f"RelayPort reads version {schema_version} only"
            )
    except BaseException:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def open_read_only(path: Path) -> Iterator[sqlite3.Connection]:
    """Open an existing file to read it, whatever its version, and close it afterwards."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        yield conn
    finally:
        conn.close()


def column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    """Return the columns of *table*: none when there is no such table."""
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
