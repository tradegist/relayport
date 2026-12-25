"""Unit tests for the console API wiring: flag off, startup validation."""

import os
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from relay_core.console.test_support import (
    CSRF_HEADERS,
    NOTIFIERS_PATH,
    PASSWORD,
    SESSION_PATH,
    make_relay,
)
from relay_core.routes import create_app


class TestConsoleDisabled(AioHTTPTestCase):
    """With the flag off the console API does not exist."""

    async def get_application(self) -> web.Application:
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "false"}):
            return create_app([make_relay()])

    async def test_console_routes_are_not_registered(self) -> None:
        for method, path in (("GET", NOTIFIERS_PATH), ("POST", SESSION_PATH), ("GET", SESSION_PATH)):
            resp = await self.client.request(method, path, headers=CSRF_HEADERS)
            self.assertEqual(resp.status, 404, f"{method} {path}")

    async def test_health_still_works(self) -> None:
        resp = await self.client.get("/health")
        self.assertEqual(resp.status, 200)


class TestConsoleStartupValidation(unittest.TestCase):
    """A bad console config stops the relay at boot, not at the first request."""

    def test_missing_password_fails_fast(self) -> None:
        env = {"WEB_CONSOLE_ENABLED": "true", "CONSOLE_PASSWORD": ""}
        with patch.dict(os.environ, env), self.assertRaises(SystemExit) as ctx:
            create_app([make_relay()])
        self.assertIn("CONSOLE_PASSWORD", str(ctx.exception))

    def test_short_password_fails_fast(self) -> None:
        env = {"WEB_CONSOLE_ENABLED": "true", "CONSOLE_PASSWORD": "short"}
        with patch.dict(os.environ, env), self.assertRaises(SystemExit):
            create_app([make_relay()])

    def test_password_shorter_than_15_characters_fails_fast(self) -> None:
        env = {"WEB_CONSOLE_ENABLED": "true", "CONSOLE_PASSWORD": "fourteen-chars"}
        with patch.dict(os.environ, env), self.assertRaises(SystemExit) as ctx:
            create_app([make_relay()])
        self.assertIn("at least 15", str(ctx.exception))

    def test_invalid_user_name_fails_fast(self) -> None:
        env = {
            "WEB_CONSOLE_ENABLED": "true",
            "CONSOLE_PASSWORD": PASSWORD,
            "CONSOLE_USER": "admin@example.com",
        }
        with patch.dict(os.environ, env), self.assertRaises(SystemExit) as ctx:
            create_app([make_relay()])
        self.assertIn("CONSOLE_USER", str(ctx.exception))

    def test_invalid_flag_fails_fast(self) -> None:
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "maybe"}), \
             self.assertRaises(SystemExit):
            create_app([make_relay()])


if __name__ == "__main__":
    unittest.main()
