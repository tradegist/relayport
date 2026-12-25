"""Unit tests for opening the web console config store file."""

import stat
import tempfile
import unittest
from pathlib import Path

from relay_core.console_db.connection import connect


class TestInitDb(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "config" / "console.db")

    def test_creates_parent_dir_and_owner_only_file(self) -> None:
        """The file holds plaintext secrets — it must not be group/world readable."""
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
        self.assertEqual(tables, {"console_meta", "notifiers", "users", "sessions"})

    def test_reopening_keeps_what_was_written(self) -> None:
        with connect(self.db_path) as conn:
            conn.execute("INSERT INTO console_meta (key, value) VALUES ('marker', '1')")
            conn.commit()
        with connect(self.db_path) as conn:
            rows = conn.execute("SELECT key, value FROM console_meta").fetchall()
        self.assertEqual(rows, [("marker", "1")])


if __name__ == "__main__":
    unittest.main()
