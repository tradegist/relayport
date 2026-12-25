"""Unit tests for the console db env getters."""

import os
import unittest
from unittest.mock import patch

from relay_core.console_db.settings import DEFAULT_CONSOLE_DB_PATH, get_console_db_path


class TestGetConsoleDbPath(unittest.TestCase):
    def test_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_console_db_path(), DEFAULT_CONSOLE_DB_PATH)

    def test_override(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_DB_PATH": "/tmp/x/console.db"}, clear=True):
            self.assertEqual(get_console_db_path(), "/tmp/x/console.db")


if __name__ == "__main__":
    unittest.main()
