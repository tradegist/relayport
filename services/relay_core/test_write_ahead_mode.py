"""Tests for write_ahead_mode.py."""

import contextlib
import sqlite3
import tempfile
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

from relay_core import dedup
from relay_core.console_db import connection as console_db
from relay_core.deliveries import store as deliveries_db
from relay_core.write_ahead_mode import switch_to_write_ahead_mode


class TestSwitchToWriteAheadMode(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "new.sqlite"

    def _connect(self) -> sqlite3.Connection:
        # No wait of its own: a switch that SQLite refuses at once has none.
        conn = sqlite3.connect(str(self.path), timeout=0, check_same_thread=False)
        self.addCleanup(conn.close)
        return conn

    def _lock_the_file(self) -> sqlite3.Connection:
        other = self._connect()
        other.execute("BEGIN EXCLUSIVE")
        return other

    def _mode(self, conn: sqlite3.Connection) -> str:
        mode: str = conn.execute("PRAGMA journal_mode").fetchone()[0]
        return mode

    def test_new_file_is_switched(self) -> None:
        conn = self._connect()
        switch_to_write_ahead_mode(conn)
        self.assertEqual(self._mode(conn), "wal")

    def test_locked_file_is_switched_once_it_is_free(self) -> None:
        conn, other = self._connect(), self._lock_the_file()
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            conn.execute("PRAGMA journal_mode=WAL")
        release = threading.Timer(0.05, other.rollback)
        release.start()
        self.addCleanup(release.join)
        switch_to_write_ahead_mode(conn)
        self.assertEqual(self._mode(conn), "wal")

    def test_file_that_stays_locked_is_an_error_after_the_limit(self) -> None:
        conn = self._connect()
        self._lock_the_file()
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            switch_to_write_ahead_mode(conn, wait_limit_s=0.05)

    def test_another_error_is_not_tried_again(self) -> None:
        self._connect().execute("CREATE TABLE things (name TEXT)")
        conn = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=0)
        self.addCleanup(conn.close)
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
            switch_to_write_ahead_mode(conn)
        self.assertEqual(len(statements), 1)

    def test_error_without_a_code_is_not_tried_again(self) -> None:
        statements: list[str] = []

        class _FailsWithoutCode(sqlite3.Connection):
            def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
                statements.append(sql)
                raise sqlite3.OperationalError("database is locked")

        conn = sqlite3.connect(str(self.path), factory=_FailsWithoutCode)
        self.addCleanup(conn.close)
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            switch_to_write_ahead_mode(conn)
        self.assertEqual(len(statements), 1)

    def test_file_in_the_mode_needs_no_lock(self) -> None:
        with contextlib.closing(self._connect()) as first:
            switch_to_write_ahead_mode(first)
            first.execute("CREATE TABLE things (name TEXT)")
            first.execute("BEGIN IMMEDIATE")
            switch_to_write_ahead_mode(self._connect(), wait_limit_s=0)


class TestNewFileOpenedBySeveralThreads(unittest.TestCase):
    """The real race. Without the repeats, about one round in ten fails."""

    _ROUNDS = 60
    _THREADS = 5

    def test_every_thread_gets_a_connection(self) -> None:
        databases: dict[str, Callable[[str], sqlite3.Connection]] = {
            "console": console_db.init_db,
            "deliveries": deliveries_db.init_db,
            "dedup": dedup.init_db,
        }
        for name, init_db in databases.items():
            with self.subTest(database=name), tempfile.TemporaryDirectory() as directory:
                errors: list[Exception] = []
                for number in range(self._ROUNDS):
                    errors += self._open_at_once(init_db, str(Path(directory) / f"{number}.sqlite"))
                self.assertEqual(errors, [])

    def _open_at_once(
        self, init_db: Callable[[str], sqlite3.Connection], path: str,
    ) -> list[Exception]:
        start = threading.Barrier(self._THREADS)
        errors: list[Exception] = []

        def open_and_close() -> None:
            start.wait()
            try:
                init_db(path).close()
            except Exception as exc:  # reported by the assertion
                errors.append(exc)

        threads = [threading.Thread(target=open_and_close) for _ in range(self._THREADS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return errors
