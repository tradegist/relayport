"""SQLite files that carry a schema version.

The console db and the deliveries db store their schema version in the
file (``PRAGMA user_version``). A file is opened only when its version is
the one this build reads. Any other file is refused, never upgraded and
never read with the wrong idea of what its rows mean.

SQLite leaves what was deleted or overwritten in the file and in its -wal
file. ``remove_deleted_content`` removes it from both.

Threading: a ``sqlite3.Connection`` is never shared across threads. It is
opened inside the thread that uses it. Within one thread, the steps of one
piece of work can use the same one: see ``VersionedDbConnections``.
"""

import contextlib
import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

from relay_core.write_ahead_mode import switch_to_write_ahead_mode

log = logging.getLogger("versioned_db")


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
    finds the schema in place. Both reads are inside it: between two reads
    outside, the other connection can create the tables and the version.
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
        switch_to_write_ahead_mode(conn)
        found = _read_schema_version(conn)
        if found == 0:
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
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """One transaction that holds the write lock from its start. Commits at the end.

    Nothing of it stays open when it fails, at its commit either: the next
    write on the same connection can neither commit it nor be refused for it.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


class _SharedConnection:
    """The connection that one thread uses for one piece of work."""

    def __init__(self, path: str) -> None:
        self.path = path
        # None until the first use: work that needs no database opens none.
        self.conn: sqlite3.Connection | None = None
        self.is_damaged = False

    def can_be_lent(self, path: str) -> bool:
        """False while a transaction is open on it: a second user could commit it."""
        if path != self.path or self.is_damaged:
            return False
        return self.conn is None or not self.conn.in_transaction


class VersionedDbConnections:
    """The connections to one kind of file. One per database module.

    ``connect`` opens a connection for its block and closes it afterwards.
    Inside ``share_in_thread``, it lends the thread's shared connection
    instead, which the first ``connect`` opens and the end of the sharing
    closes. What a block sees is the same either way: no transaction is open
    at its start, and what it did not commit is rolled back at its end.
    """

    def __init__(
        self, open_db: Callable[[str], sqlite3.Connection], get_path: Callable[[], str],
    ) -> None:
        self._open_db = open_db
        self._get_path = get_path
        # Per thread, so a connection can never reach another one.
        self._of_thread = threading.local()

    def _get_shared(self) -> _SharedConnection | None:
        shared: _SharedConnection | None = getattr(self._of_thread, "shared", None)
        return shared

    @contextlib.contextmanager
    def connect(self, db_path: str | None = None) -> Iterator[sqlite3.Connection]:
        """Give a connection for the length of the block, in the current thread."""
        path = db_path or self._get_path()
        shared = self._get_shared()
        if shared is None or not shared.can_be_lent(path):
            with contextlib.closing(self._open_db(path)) as conn:
                yield conn
            return
        if shared.conn is None:
            shared.conn = self._open_db(path)
        try:
            yield shared.conn
        finally:
            _roll_back_what_is_open(shared)

    @contextlib.contextmanager
    def share_in_thread(self) -> Iterator[None]:
        """Have every ``connect`` of this thread use one connection during the block.

        For blocking code that runs in one thread from start to end. Never
        around an ``await``: another task of the event loop's thread would be
        lent the same connection. Inside another sharing it changes nothing.
        """
        if self._get_shared() is not None:
            yield
            return
        shared = _SharedConnection(self._get_path())
        self._of_thread.shared = shared
        try:
            yield
        finally:
            self._of_thread.shared = None
            if shared.conn is not None:
                shared.conn.close()


def _roll_back_what_is_open(shared: _SharedConnection) -> None:
    if shared.conn is None or not shared.conn.in_transaction:
        return
    try:
        shared.conn.rollback()
    except sqlite3.Error as exc:
        # Closing it ends the transaction, whose lock would keep out every other
        # connection. Whoever still holds it gets a ``sqlite3.ProgrammingError``.
        shared.is_damaged = True
        shared.conn.close()
        log.error("A shared database connection cannot be rolled back (%s)", type(exc).__name__)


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
