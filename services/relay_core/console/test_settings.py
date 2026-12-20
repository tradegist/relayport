"""Unit tests for web console env getters."""

import os
import unittest
from unittest.mock import patch

from relay_core.console.settings import (
    DEFAULT_CONSOLE_DB_PATH,
    get_console_db_path,
    get_console_password,
    get_session_ttl_s,
    is_web_console_enabled,
)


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


class TestGetConsolePassword(unittest.TestCase):
    def test_returns_stripped_password(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "  a-long-enough-password  "}, clear=True):
            self.assertEqual(get_console_password(), "a-long-enough-password")

    def test_missing_fails_fast(self) -> None:
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as ctx:
            get_console_password()
        self.assertIn("CONSOLE_PASSWORD is required", str(ctx.exception))

    def test_blank_fails_fast(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "   "}, clear=True), \
             self.assertRaises(SystemExit):
            get_console_password()

    def test_too_short_fails_fast_without_echoing_it(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "short-pw"}, clear=True), \
             self.assertRaises(SystemExit) as ctx:
            get_console_password()
        self.assertIn("too short", str(ctx.exception))
        self.assertNotIn("short-pw", str(ctx.exception))


class TestGetSessionTtl(unittest.TestCase):
    def test_default_is_24_hours(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_session_ttl_s(), 24 * 3600)

    def test_reads_hours(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_SESSION_HOURS": "2"}, clear=True):
            self.assertEqual(get_session_ttl_s(), 7200)

    def test_out_of_range_fails_fast(self) -> None:
        for value in ("0", "-1", "721"):
            with self.subTest(value=value), \
                 patch.dict(os.environ, {"CONSOLE_SESSION_HOURS": value}, clear=True), \
                 self.assertRaises(SystemExit):
                get_session_ttl_s()

    def test_non_integer_fails_fast(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_SESSION_HOURS": "a day"}, clear=True), \
             self.assertRaises(SystemExit) as ctx:
            get_session_ttl_s()
        self.assertIn("CONSOLE_SESSION_HOURS", str(ctx.exception))


class TestGetConsoleDbPath(unittest.TestCase):
    def test_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_console_db_path(), DEFAULT_CONSOLE_DB_PATH)

    def test_override(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_DB_PATH": "/tmp/x/console.db"}, clear=True):
            self.assertEqual(get_console_db_path(), "/tmp/x/console.db")


if __name__ == "__main__":
    unittest.main()
