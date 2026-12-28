"""Unit tests for the web console env getters shared by every feature."""

import os
import unittest
from unittest.mock import patch

from relay_core.console.settings import get_console_public_url, is_web_console_enabled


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


class TestGetConsolePublicUrl(unittest.TestCase):
    def _get(self, value: str) -> str:
        with patch.dict(os.environ, {"CONSOLE_PUBLIC_URL": value}, clear=True):
            return get_console_public_url()

    def test_origins(self) -> None:
        for value, expected in (
            ("https://trade.example.com", "https://trade.example.com"),
            (" https://Trade.Example.com/ ", "https://trade.example.com"),
            ("https://trade.example.com:8443", "https://trade.example.com:8443"),
            ("http://localhost:5173", "http://localhost:5173"),
            ("https://localhost", "https://localhost"),
        ):
            with self.subTest(value=value):
                self.assertEqual(self._get(value), expected)

    def test_refused_without_repeating_the_value(self) -> None:
        for value in (
            "", "trade.example.com", "//trade.example.com", "http://trade.example.com",
            "ftp://trade.example.com", "https://trade.example.com/console",
            "https://trade.example.com//", "https://trade.example.com?x=1",
            "https://trade.example.com#x", "https://user:pass@trade.example.com",
            "https://user@trade.example.com", "https://1.2.3.4", "https://[::1]:80",
            "http://127.0.0.1:5173", "https://trade", "https://tr ade.example.com",
            "https://trade_x.example.com", "https://trade..example.com",
            "https://trade.example.com:port", "https://trade.example.com:99999",
            "https://trade.example.com:", "https://", "http://localhost.example.com",
        ):
            with self.subTest(value=value), self.assertRaises(SystemExit) as ctx:
                self._get(value)
            message = str(ctx.exception)
            self.assertIn("CONSOLE_PUBLIC_URL", message)
            for part in ("user", "1.2.3.4", "127.0.0.1", "trade_x", "ade.example.com/console"):
                self.assertNotIn(part, message)


if __name__ == "__main__":
    unittest.main()
