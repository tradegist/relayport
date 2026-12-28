"""Unit tests for SQLite files that carry a schema version."""

import sqlite3
import stat
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from relay_core.versioned_db import (
    DeletedContentError,
    SchemaVersionError,
    open_versioned_db,
    remove_deleted_content,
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


if __name__ == "__main__":
    unittest.main()
