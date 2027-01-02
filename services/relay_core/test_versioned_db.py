"""Unit tests for SQLite files that carry a schema version."""

import contextlib
import sqlite3
import stat
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

from relay_core import versioned_db
from relay_core.versioned_db import (
    DeletedContentError,
    SchemaVersionError,
    VersionedDbConnections,
    open_versioned_db,
    remove_deleted_content,
    write_transaction,
)

_DESCRIPTION = "The test db"

_REAL_CONNECT = sqlite3.connect


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS things (name TEXT PRIMARY KEY)")


def _schema_version(path: Path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        version: int = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    return version


class _TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "config"
        self.path = self.dir / "things.sqlite"

    def _open(self, schema_version: int = 3) -> sqlite3.Connection:
        conn = open_versioned_db(
            self.path, schema_version=schema_version, create_schema=_create_schema,
            file_description=_DESCRIPTION,
        )
        self.addCleanup(conn.close)
        return conn


class TestOpenVersionedDb(_TempDirTestCase):
    def test_new_file_gets_the_schema_and_the_version(self) -> None:
        conn = self._open()
        conn.execute("INSERT INTO things VALUES ('a')")
        conn.commit()
        self.assertEqual(_schema_version(self.path), 3)

    def test_new_file_is_owner_only(self) -> None:
        self._open()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_file_of_the_same_version_opens_and_keeps_its_rows(self) -> None:
        conn = self._open()
        conn.execute("INSERT INTO things VALUES ('a')")
        conn.commit()
        conn.close()
        self.assertEqual(self._open().execute("SELECT name FROM things").fetchall(), [("a",)])

    def test_file_of_another_version_is_refused(self) -> None:
        self._open(schema_version=3).close()
        for other in (2, 4):
            with self.subTest(reads=other), self.assertRaises(SchemaVersionError) as ctx:
                self._open(schema_version=other)
            self.assertIn("schema version 3", str(ctx.exception))
            self.assertIn(_DESCRIPTION, str(ctx.exception))

    def test_file_with_tables_but_no_version_is_refused(self) -> None:
        self.dir.mkdir(parents=True)
        conn = sqlite3.connect(str(self.path))
        conn.execute("CREATE TABLE things (name TEXT PRIMARY KEY)")
        conn.commit()
        conn.close()
        with self.assertRaises(SchemaVersionError) as ctx:
            self._open()
        self.assertIn("no schema version", str(ctx.exception))

    def test_file_that_another_connection_creates_after_its_version_was_read(self) -> None:
        read_version = versioned_db._read_schema_version
        has_let_another_create = False

        def read_then_let_another_create(conn: sqlite3.Connection) -> int:
            nonlocal has_let_another_create
            version = read_version(conn)
            if not has_let_another_create:
                has_let_another_create = True
                self._open()
            return version

        with unittest.mock.patch.object(
            versioned_db, "_read_schema_version", read_then_let_another_create,
        ):
            conn = self._open()
        self.assertEqual(conn.execute("SELECT * FROM things").fetchall(), [])

    def test_refusal_does_not_name_the_path(self) -> None:
        self._open(schema_version=3).close()
        with self.assertRaises(SchemaVersionError) as ctx:
            self._open(schema_version=4)
        self.assertNotIn(str(self.dir), str(ctx.exception))

    def test_a_refused_file_is_not_changed(self) -> None:
        self._open(schema_version=3).close()
        with self.assertRaises(SchemaVersionError):
            self._open(schema_version=4)
        self.assertEqual(_schema_version(self.path), 3)

    def test_schema_that_fails_to_create_leaves_no_version(self) -> None:
        def broken_schema(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE things (name TEXT PRIMARY KEY)")
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            open_versioned_db(
                self.path, schema_version=3, create_schema=broken_schema,
                file_description=_DESCRIPTION,
            )
        # Rolled back as a whole: the next open starts from an empty file.
        self._open().execute("INSERT INTO things VALUES ('a')")


class TestRemoveDeletedContent(_TempDirTestCase):
    def test_deleted_rows_are_in_neither_the_file_nor_the_write_ahead_file(self) -> None:
        conn = self._open()
        conn.executemany(
            "INSERT INTO things VALUES (?)", [(f"readable-value-{n}",) for n in range(500)],
        )
        conn.commit()
        conn.execute("DELETE FROM things WHERE name != 'readable-value-0'")
        conn.execute("UPDATE things SET name = 'kept'")
        conn.commit()
        remove_deleted_content(conn, file_description=_DESCRIPTION)
        for path in self.dir.iterdir():
            self.assertNotIn(b"readable-value", path.read_bytes(), path.name)
        self.assertEqual(conn.execute("SELECT name FROM things").fetchall(), [("kept",)])

    def test_file_that_another_connection_reads_is_reported(self) -> None:
        """Its -wal file cannot be emptied, so the replaced value may still be there."""
        conn = self._open()
        conn.execute("INSERT INTO things VALUES ('readable-value')")
        conn.commit()
        reader = sqlite3.connect(str(self.path))
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM things").fetchall()
        with unittest.mock.patch(
            "relay_core.versioned_db.sqlite3.connect",
            lambda path, timeout: _REAL_CONNECT(path, timeout=0.05),
        ):
            writer = self._open()
        writer.execute("UPDATE things SET name = 'kept'")
        writer.commit()
        with self.assertRaisesRegex(DeletedContentError, _DESCRIPTION) as ctx:
            remove_deleted_content(writer, file_description=_DESCRIPTION)
        self.assertNotIn(str(self.dir), str(ctx.exception))


class TestVersionedDbConnections(_TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.opened: list[sqlite3.Connection] = []
        self.connections = VersionedDbConnections(self._open_and_keep, lambda: str(self.path))

    def _open_and_keep(self, path: str) -> sqlite3.Connection:
        conn = open_versioned_db(
            Path(path), schema_version=3, create_schema=_create_schema,
            file_description=_DESCRIPTION,
        )
        self.opened.append(conn)
        return conn

    def _names(self) -> list[str]:
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            return [name for (name,) in conn.execute("SELECT name FROM things ORDER BY name")]

    def _assert_closed(self, conn: sqlite3.Connection) -> None:
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_each_block_has_its_own_connection(self) -> None:
        with self.connections.connect() as first, self.connections.connect() as second:
            self.assertIsNot(first, second)
        for conn in (first, second):
            self._assert_closed(conn)

    def test_blocks_of_a_sharing_use_one_connection_closed_at_its_end(self) -> None:
        with self.connections.share_in_thread():
            with self.connections.connect() as first, self.connections.connect() as nested:
                self.assertIs(nested, first)
            with self.connections.connect() as second:
                self.assertIs(second, first)
        self._assert_closed(first)
        with self.connections.connect() as after:
            self.assertIsNot(after, first)

    def test_sharing_that_needs_no_database_opens_none(self) -> None:
        with self.connections.share_in_thread():
            pass
        self.assertEqual(self.opened, [])
        self.assertFalse(self.path.exists())

    def test_sharing_inside_another_goes_on_after_it(self) -> None:
        with self.connections.share_in_thread():
            with self.connections.share_in_thread(), self.connections.connect():
                pass
            with self.connections.connect() as conn:
                conn.execute("SELECT 1")
        self.assertEqual(len(self.opened), 1)

    def test_what_a_block_did_not_commit_is_rolled_back(self) -> None:
        with self.connections.share_in_thread():
            with self.connections.connect() as conn:
                conn.execute("INSERT INTO things VALUES ('left open')")
            with self.connections.connect() as conn:
                self.assertFalse(conn.in_transaction)
                conn.execute("INSERT INTO things VALUES ('committed')")
                conn.commit()
        self.assertEqual(self._names(), ["committed"])

    def test_block_inside_a_transaction_has_its_own_connection(self) -> None:
        """Lent the same one, it could commit what the outer block did not finish."""
        with self.connections.share_in_thread(), self.connections.connect() as outer:
            outer.execute("BEGIN IMMEDIATE")
            outer.execute("INSERT INTO things VALUES ('unfinished')")
            with self.connections.connect() as inner:
                self.assertIsNot(inner, outer)
                self.assertEqual(inner.execute("SELECT name FROM things").fetchall(), [])
            self.assertTrue(outer.in_transaction)
            outer.rollback()

    def test_another_file_has_its_own_connection(self) -> None:
        with self.connections.share_in_thread(), self.connections.connect() as conn:
            other_path = str(self.dir / "other.sqlite")
            with self.connections.connect(other_path) as other:
                self.assertIsNot(other, conn)
            self._assert_closed(other)

    def test_another_thread_never_gets_the_connection(self) -> None:
        in_thread: list[sqlite3.Connection] = []

        def use_in_thread() -> None:
            with self.connections.connect() as conn:
                conn.execute("SELECT 1")
                in_thread.append(conn)

        with self.connections.share_in_thread(), self.connections.connect() as conn:
            thread = threading.Thread(target=use_in_thread)
            thread.start()
            thread.join(5)
        self.assertEqual(len(in_thread), 1)
        self.assertIsNot(in_thread[0], conn)

    def test_block_sees_what_another_connection_committed_meanwhile(self) -> None:
        with self.connections.share_in_thread():
            with self.connections.connect() as conn:
                self.assertEqual(conn.execute("SELECT name FROM things").fetchall(), [])
            with contextlib.closing(sqlite3.connect(str(self.path))) as other:
                other.execute("INSERT INTO things VALUES ('a')")
                other.commit()
            with self.connections.connect() as conn:
                self.assertEqual(conn.execute("SELECT name FROM things").fetchall(), [("a",)])

    def test_file_that_could_not_be_opened_is_tried_by_the_next_block(self) -> None:
        with self.connections.share_in_thread():
            with unittest.mock.patch(
                "sqlite3.connect", side_effect=sqlite3.OperationalError("unable to open"),
            ), self.assertRaises(sqlite3.OperationalError), self.connections.connect():
                pass
            with self.connections.connect() as conn:
                conn.execute("SELECT 1")

    def test_connection_that_cannot_be_rolled_back_is_closed_and_replaced(self) -> None:
        class _NoRollback(sqlite3.Connection):
            def rollback(self) -> None:
                raise sqlite3.OperationalError("disk I/O error")

        def connect_without_rollback(path: str, **options: Any) -> sqlite3.Connection:
            return _REAL_CONNECT(path, factory=_NoRollback, **options)

        self._open().close()
        with self.connections.share_in_thread():
            with unittest.mock.patch("sqlite3.connect", connect_without_rollback), \
                 self.assertLogs("versioned_db", level="ERROR"), \
                 self.connections.connect() as damaged:
                damaged.execute("BEGIN IMMEDIATE")
            self._assert_closed(damaged)
            # The write lock of the one that was closed is free.
            with self.connections.connect() as conn, write_transaction(conn):
                conn.execute("INSERT INTO things VALUES ('a')")
        self.assertEqual(self._names(), ["a"])


class TestWriteTransaction(_TempDirTestCase):
    def test_commits_at_its_end(self) -> None:
        conn = self._open()
        with write_transaction(conn):
            conn.execute("INSERT INTO things VALUES ('a')")
        self.assertFalse(conn.in_transaction)
        self.assertEqual(self._open().execute("SELECT name FROM things").fetchall(), [("a",)])

    def test_failure_leaves_nothing_open(self) -> None:
        conn = self._open()
        with self.assertRaises(ValueError), write_transaction(conn):
            conn.execute("INSERT INTO things VALUES ('a')")
            raise ValueError
        self.assertFalse(conn.in_transaction)
        self.assertEqual(conn.execute("SELECT name FROM things").fetchall(), [])

    def test_commit_that_fails_leaves_nothing_that_a_later_write_would_commit(self) -> None:
        class _FailsToCommitOnce(sqlite3.Connection):
            must_fail = False

            def commit(self) -> None:
                if self.must_fail:
                    self.must_fail = False
                    raise sqlite3.OperationalError("disk is full")
                super().commit()

        self._open().close()
        conn = sqlite3.connect(str(self.path), factory=_FailsToCommitOnce)
        self.addCleanup(conn.close)
        conn.must_fail = True
        with self.assertRaises(sqlite3.OperationalError), write_transaction(conn):
            conn.execute("INSERT INTO things VALUES ('lost')")
        with write_transaction(conn):
            conn.execute("INSERT INTO things VALUES ('kept')")
        self.assertEqual(conn.execute("SELECT name FROM things").fetchall(), [("kept",)])


if __name__ == "__main__":
    unittest.main()
