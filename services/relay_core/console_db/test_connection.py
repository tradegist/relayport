"""Unit tests for opening the console db file."""

import stat
import tempfile
import unittest
from pathlib import Path

from relay_core.console_db.connection import (
    GLOBAL_TABLES,
    OWNED_TABLES,
    SCHEMA_VERSION,
    connect,
)
from relay_core.versioned_db import SchemaVersionError


class TestInitDb(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "config" / "console.sqlite")

    def test_creates_parent_dir_and_owner_only_file(self) -> None:
        """Encrypted or not, it must not be group/world readable."""
        with connect(self.db_path):
            pass
        mode = stat.S_IMODE(Path(self.db_path).stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_creates_every_features_tables(self) -> None:
        """A feature whose tables are not created here cannot store anything."""
        with connect(self.db_path) as conn:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
        self.assertEqual(
            tables, {"console_meta", "notifiers", "google_connections", "users", "sessions"},
        )

    def test_reopening_keeps_what_was_written(self) -> None:
        with connect(self.db_path) as conn:
            conn.execute("INSERT INTO console_meta (key, value) VALUES ('marker', '1')")
            conn.commit()
        with connect(self.db_path) as conn:
            rows = conn.execute("SELECT key, value FROM console_meta").fetchall()
        self.assertEqual(rows, [("marker", "1")])


    def test_new_file_carries_the_schema_version(self) -> None:
        with connect(self.db_path) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_file_of_another_schema_version_is_refused(self) -> None:
        with connect(self.db_path) as conn:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            conn.commit()
        with self.assertRaises(SchemaVersionError) as ctx, connect(self.db_path):
            pass
        self.assertIn("The console db", str(ctx.exception))


class TestOwnedAndGlobalTables(unittest.TestCase):
    """Every table is declared owned or global, so that a new one cannot be
    added without deciding which it is."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "console.sqlite")

    def test_every_table_is_classified(self) -> None:
        with connect(self.db_path) as conn:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
        self.assertEqual(tables, OWNED_TABLES | GLOBAL_TABLES)
        self.assertEqual(OWNED_TABLES & GLOBAL_TABLES, frozenset())

    def test_an_owned_table_has_a_required_owner_and_a_global_one_has_none(self) -> None:
        with connect(self.db_path) as conn:
            for table in sorted(OWNED_TABLES | GLOBAL_TABLES):
                # PRAGMA table_info rows: (cid, name, type, notnull, default, pk).
                is_required_by_column = {
                    row[1]: bool(row[3]) for row in conn.execute(f"PRAGMA table_info({table})")
                }
                with self.subTest(table=table):
                    if table in OWNED_TABLES:
                        self.assertIs(is_required_by_column.get("owner_id"), True)
                    else:
                        self.assertNotIn("owner_id", is_required_by_column)


if __name__ == "__main__":
    unittest.main()
