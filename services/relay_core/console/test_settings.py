"""Unit tests for the web console env getters shared by every feature."""

import os
import unittest
from unittest.mock import patch

from relay_core.console.settings import is_web_console_enabled


class TestIsWebConsoleEnabled(unittest.TestCase):
    def test_unset_is_off(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(is_web_console_enabled())

    def test_truthy_values(self) -> None:
        for value in ("true", "TRUE", "1", "yes", "  true  "):
            with self.subTest(value=value), \
                 patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": value}, clear=True):
                self.assertTrue(is_web_console_enabled())

    def test_falsy_values(self) -> None:
        for value in ("false", "0", "no", "", "  "):
            with self.subTest(value=value), \
                 patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": value}, clear=True):
                self.assertFalse(is_web_console_enabled())

    def test_unrecognised_value_fails_fast(self) -> None:
        """A typo must not silently turn the console on or off."""
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "enabled"}, clear=True), \
             self.assertRaises(SystemExit) as ctx:
            is_web_console_enabled()
        self.assertIn("WEB_CONSOLE_ENABLED", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
