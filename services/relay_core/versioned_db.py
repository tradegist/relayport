"""SQLite files that carry a schema version.

The console db and the deliveries db store their schema version in the
file (``PRAGMA user_version``). A file is opened only when its version is
the one this build reads: a file written by a newer build, or by a build
from before files were versioned, is refused instead of being read with
the wrong idea of what its rows mean.

A file from before versions existed has another file name. It is never
opened in place: ``copy_legacy_db`` makes the versioned file from it once
and leaves it as it is.

Threading: a ``sqlite3.Connection`` is never shared across threads. Every
caller opens its own connection inside the thread that uses it.
"""

import contextlib
import fcntl
import os
import sqlite3
import tempfile
from collections.abc import Callable, Collection, Iterator
from pathlib import Path

_WORKING_COPY_SUFFIX = ".migrating"


class SchemaVersionError(Exception):
    """A database file does not have the schema version this build reads.

    The message names the kind of file and both versions, never its path.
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
                f"{file_description} holds tables but no schema version: it was "
                "written by a RelayPort that did not version its files, and this "
                f"one reads version {schema_version} only"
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


def drop_tables_except(conn: sqlite3.Connection, kept_tables: Collection[str]) -> None:
    """Drop every table that is not in *kept_tables*. Does not commit.

    For the working copy of a legacy file: a table this build does not know
    would stay in the versioned file without anything reading or pruning it.
    """
    names = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'",
        )
    ]
    for name in names:
        if name not in kept_tables:
            conn.execute(f'DROP TABLE "{name}"')


@contextlib.contextmanager
def _exclusive_directory_lock(directory: Path) -> Iterator[None]:
    """Hold an exclusive lock on *directory*, waiting for another holder.

    The lock is on the directory itself, so it leaves no lock file behind,
    and the system releases it when the process ends, however it ends. It
    only keeps out callers that take it too, not SQLite connections.
    """
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _remove_working_copies(new_path: Path) -> None:
    """Delete every working copy made for *new_path*.

    Call it with the directory locked: without the lock, a working copy may
    be one that another process is still upgrading.
    """
    pattern = f"{new_path.name}.*{_WORKING_COPY_SUFFIX}*"
    for leftover in new_path.parent.glob(pattern):
        leftover.unlink(missing_ok=True)


def copy_legacy_db(
    *,
    legacy_path: Path,
    new_path: Path,
    schema_version: int,
    upgrade: Callable[[sqlite3.Connection], None],
) -> bool:
    """Make the versioned file at *new_path* from the unversioned *legacy_path*.

    Does nothing when *new_path* exists (it was made before) or when there
    is no legacy file (a new deployment). Otherwise:

    1. The legacy file is copied with SQLite's backup API into a working
       copy next to *new_path*. A plain file copy of a write-ahead database
       can miss its most recent writes. The legacy file is opened read-only
       and stays as it is.
    2. *upgrade* brings the working copy to the current schema, and the
       version is stamped, in one transaction. *upgrade* must not commit.
    3. The working copy is published under *new_path*, only if no file has
       that name yet.

    The new file appears complete or not at all, so an interrupted run is
    simply done again from the legacy file at the next start.

    Calls that overlap, from two processes starting together, take turns:
    the first makes the file, and the others wait and then find it made.

    Returns True when this call made the file.
    """
    if new_path.exists() or not legacy_path.exists():
        return False

    new_path.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive_directory_lock(new_path.parent):
        # Another process may have made it while this one waited.
        if new_path.exists():
            return False
        return _publish_upgraded_copy(legacy_path, new_path, schema_version, upgrade)


def _publish_upgraded_copy(
    legacy_path: Path,
    new_path: Path,
    schema_version: int,
    upgrade: Callable[[sqlite3.Connection], None],
) -> bool:
    """Do the three steps of ``copy_legacy_db``, with the directory locked."""
    # Left behind by a run that was interrupted.
    _remove_working_copies(new_path)
    # mkstemp creates the file owner-only: it holds what the legacy file holds.
    handle, working_name = tempfile.mkstemp(
        dir=new_path.parent, prefix=f"{new_path.name}.", suffix=_WORKING_COPY_SUFFIX,
    )
    os.close(handle)
    working_path = Path(working_name)
    try:
        source = sqlite3.connect(
            f"{legacy_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0,
        )
        target = sqlite3.connect(str(working_path), timeout=5.0)
        try:
            source.backup(target)
            target.execute("BEGIN IMMEDIATE")
            try:
                upgrade(target)
                target.execute(f"PRAGMA user_version = {schema_version}")
            except BaseException:
                target.rollback()
                raise
            target.commit()
            # One file with everything in it, and no -wal file next to it,
            # before it is published. Opening it later turns WAL back on.
            target.execute("PRAGMA journal_mode=DELETE")
        finally:
            source.close()
            target.close()
        # A hard link fails when the name is taken, which a rename would
        # overwrite: a file made without the lock is never replaced.
        with contextlib.suppress(FileExistsError):
            os.link(working_path, new_path)
            return True
        return False
    finally:
        _remove_working_copies(new_path)
