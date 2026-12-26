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

from relay_core.versioned_db import (
    DeletedContentError,
    SchemaVersionError,
    UpgradeStep,
    copy_legacy_db,
    delete_legacy_db,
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


class TestUpgradeSteps(_TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.steps_run: list[int] = []

    def _step(self, from_version: int) -> UpgradeStep:
        def step(conn: sqlite3.Connection) -> None:
            self.steps_run.append(from_version)
            conn.execute("UPDATE things SET name = 'replaced' WHERE name = 'readable-value'")
        return step

    def _upgrade(self, steps: dict[int, UpgradeStep]) -> sqlite3.Connection:
        conn = open_versioned_db(
            self.path, schema_version=3, create_schema=_create_schema,
            file_description=_DESCRIPTION, upgrade_steps=steps,
        )
        self.addCleanup(conn.close)
        return conn

    def _create_version(self, version: int) -> None:
        conn = self._open(schema_version=version)
        conn.execute("INSERT INTO things VALUES ('readable-value')")
        conn.commit()
        conn.close()

    def test_steps_run_in_order_up_to_the_current_version(self) -> None:
        self._create_version(1)
        steps = {2: self._step(2), 1: self._step(1)}
        conn = self._upgrade(steps)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone(), (3,))
        self.assertEqual(self.steps_run, [1, 2])
        self._upgrade(steps)
        self.assertEqual(self.steps_run, [1, 2])

    def test_what_a_step_replaced_is_in_no_file(self) -> None:
        self._create_version(2)
        self._upgrade({2: self._step(2)})
        for path in self.dir.iterdir():
            self.assertNotIn(b"readable-value", path.read_bytes(), path.name)

    def test_step_that_fails_changes_nothing_and_runs_again(self) -> None:
        self._create_version(2)

        def broken_step(conn: sqlite3.Connection) -> None:
            self._step(2)(conn)
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self._upgrade({2: broken_step})
        self.assertEqual(_schema_version(self.path), 2)
        conn = self._upgrade({2: self._step(2)})
        self.assertEqual(conn.execute("SELECT name FROM things").fetchall(), [("replaced",)])

    def test_file_open_elsewhere_keeps_the_earlier_version(self) -> None:
        """The -wal file cannot be emptied, so the upgrade is not complete."""
        self._create_version(2)
        reader = sqlite3.connect(str(self.path))
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM things").fetchall()
        with unittest.mock.patch(
            "relay_core.versioned_db.sqlite3.connect",
            lambda path, timeout: _REAL_CONNECT(path, timeout=0.05),
        ), self.assertRaisesRegex(DeletedContentError, _DESCRIPTION) as ctx:
            self._upgrade({2: self._step(2)})
        self.assertNotIn(str(self.dir), str(ctx.exception))
        reader.close()
        self.assertEqual(_schema_version(self.path), 2)
        self._upgrade({2: self._step(2)})
        self.assertEqual(_schema_version(self.path), 3)

    def test_newer_file_is_refused(self) -> None:
        self._create_version(4)
        with self.assertRaises(SchemaVersionError):
            self._upgrade({2: self._step(2)})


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


class TestDeleteLegacyDb(_TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.legacy_path = self.dir / "things.db"
        self._open().close()

    def _delete(self) -> bool:
        return delete_legacy_db(legacy_path=self.legacy_path, new_path=self.path)

    def _create_unversioned(self) -> None:
        conn = sqlite3.connect(str(self.legacy_path))
        conn.execute("CREATE TABLE things (name TEXT)")
        conn.close()

    def test_file_and_its_side_files_are_deleted(self) -> None:
        self._create_unversioned()
        for suffix in ("-wal", "-shm"):
            self.legacy_path.with_name(f"things.db{suffix}").touch()
        self.assertTrue(self._delete())
        self.assertEqual([path.name for path in self.dir.iterdir()], ["things.sqlite"])

    def test_side_files_are_deleted_when_the_file_is_already_gone(self) -> None:
        self.legacy_path.with_name("things.db-wal").touch()
        self.assertTrue(self._delete())
        self.assertEqual([path.name for path in self.dir.iterdir()], ["things.sqlite"])

    def test_current_file_under_the_earlier_name_is_kept(self) -> None:
        self.assertFalse(delete_legacy_db(legacy_path=self.path, new_path=self.path))
        self.assertTrue(self.path.exists())

    def test_versioned_file_is_kept(self) -> None:
        self.path.rename(self.legacy_path)
        self._open().close()
        self.assertFalse(self._delete())
        self.assertTrue(self.legacy_path.exists())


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
