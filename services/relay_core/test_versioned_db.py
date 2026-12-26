"""Unit tests for SQLite files that carry a schema version."""

import fcntl
import hashlib
import sqlite3
import stat
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

from relay_core.versioned_db import SchemaVersionError, copy_legacy_db, open_versioned_db

_DESCRIPTION = "The test db"


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS things (name TEXT PRIMARY KEY)")


def _schema_version(path: Path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        version: int = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    return version


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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
        """What a file written before versions existed looks like."""
        self.dir.mkdir(parents=True)
        legacy = sqlite3.connect(str(self.path))
        legacy.execute("CREATE TABLE things (name TEXT PRIMARY KEY)")
        legacy.commit()
        legacy.close()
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


class TestCopyLegacyDb(_TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.legacy_path = self.dir / "things.db"

    def _create_legacy(self, *, write_ahead: bool = False) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.legacy_path))
        if write_ahead:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE things (name TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO things VALUES ('from-legacy')")
        conn.commit()
        conn.close()

    def _upgrade(self, conn: sqlite3.Connection) -> None:
        conn.execute("ALTER TABLE things ADD COLUMN owner TEXT")
        conn.execute("UPDATE things SET owner = 'admin'")

    def _copy(self) -> bool:
        return copy_legacy_db(
            legacy_path=self.legacy_path, new_path=self.path, schema_version=3,
            upgrade=self._upgrade,
        )

    def test_makes_the_new_file_with_the_rows_upgraded_and_the_version(self) -> None:
        self._create_legacy()
        self.assertTrue(self._copy())
        conn = self._open()
        self.assertEqual(
            conn.execute("SELECT name, owner FROM things").fetchall(), [("from-legacy", "admin")],
        )

    def test_legacy_file_is_left_byte_for_byte(self) -> None:
        self._create_legacy()
        before = _sha256(self.legacy_path)
        self._copy()
        self.assertEqual(_sha256(self.legacy_path), before)
        self.assertEqual(_schema_version(self.legacy_path), 0)

    def test_new_file_is_owner_only_and_alone(self) -> None:
        """One file, with no working copy or -wal file left next to it."""
        self._create_legacy()
        self._copy()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(
            sorted(p.name for p in self.dir.iterdir()), ["things.db", "things.sqlite"],
        )

    def test_writes_still_in_the_write_ahead_file_are_copied(self) -> None:
        """A plain file copy of a write-ahead database can miss them."""
        self._create_legacy(write_ahead=True)
        writer = sqlite3.connect(str(self.legacy_path))
        self.addCleanup(writer.close)
        writer.execute("INSERT INTO things VALUES ('not-checkpointed')")
        writer.commit()
        self.assertTrue(self._copy())
        names = {row[0] for row in self._open().execute("SELECT name FROM things")}
        self.assertEqual(names, {"from-legacy", "not-checkpointed"})

    def test_does_nothing_without_a_legacy_file(self) -> None:
        self.assertFalse(self._copy())
        self.assertFalse(self.path.exists())

    def test_does_nothing_when_the_new_file_exists(self) -> None:
        self._create_legacy()
        conn = self._open()
        conn.execute("INSERT INTO things VALUES ('already-here')")
        conn.commit()
        self.assertFalse(self._copy())
        self.assertEqual(conn.execute("SELECT name FROM things").fetchall(), [("already-here",)])

    def test_failed_upgrade_publishes_nothing_and_can_be_run_again(self) -> None:
        self._create_legacy()

        def broken_upgrade(conn: sqlite3.Connection) -> None:
            conn.execute("DROP TABLE things")
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            copy_legacy_db(
                legacy_path=self.legacy_path, new_path=self.path, schema_version=3,
                upgrade=broken_upgrade,
            )
        self.assertEqual([p.name for p in self.dir.iterdir()], ["things.db"])
        self.assertTrue(self._copy())
        self.assertEqual(self._open().execute("SELECT COUNT(*) FROM things").fetchone(), (1,))

    def test_working_copy_of_an_interrupted_run_is_removed(self) -> None:
        self._create_legacy()
        leftover = self.dir / "things.sqlite.abc123.migrating"
        leftover.write_bytes(b"half a copy")
        self.assertTrue(self._copy())
        self.assertFalse(leftover.exists())

    def test_of_two_overlapping_calls_one_makes_the_file_and_the_other_waits(self) -> None:
        self._create_legacy()
        real_flock = fcntl.flock
        first_is_upgrading = threading.Event()
        second_is_at_the_lock = threading.Event()
        upgrade_count = 0
        results: dict[str, bool | Exception] = {}

        def flock(descriptor: int, operation: int) -> None:
            if first_is_upgrading.is_set():
                second_is_at_the_lock.set()
            real_flock(descriptor, operation)

        def upgrade(conn: sqlite3.Connection) -> None:
            nonlocal upgrade_count
            upgrade_count += 1
            if not first_is_upgrading.is_set():
                first_is_upgrading.set()
                second_is_at_the_lock.wait(timeout=5)
            self._upgrade(conn)

        def copy(name: str) -> None:
            try:
                results[name] = copy_legacy_db(
                    legacy_path=self.legacy_path, new_path=self.path, schema_version=3,
                    upgrade=upgrade,
                )
            except Exception as exc:
                results[name] = exc

        with unittest.mock.patch("relay_core.versioned_db.fcntl.flock", flock):
            first = threading.Thread(target=copy, args=("first",))
            second = threading.Thread(target=copy, args=("second",))
            first.start()
            self.assertTrue(first_is_upgrading.wait(timeout=5))
            second.start()
            first.join(timeout=10)
            second.join(timeout=10)

        self.assertEqual(results, {"first": True, "second": False})
        self.assertEqual(upgrade_count, 1)
        self.assertEqual(
            sorted(p.name for p in self.dir.iterdir()), ["things.db", "things.sqlite"],
        )
        self.assertEqual(
            self._open().execute("SELECT name, owner FROM things").fetchall(),
            [("from-legacy", "admin")],
        )


if __name__ == "__main__":
    unittest.main()
