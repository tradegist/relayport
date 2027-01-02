"""Unit tests for the access log with the web console on."""

import logging
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from relay_core.console.test_support import PASSWORD
from relay_core.routes import start_api_server
from relay_core.routes.access_log import PathOnlyAccessLogger


class TestPathOnlyAccessLogger(unittest.IsolatedAsyncioTestCase):
    async def test_line_has_no_query_and_no_referrer(self) -> None:
        async def handle(_: web.Request) -> web.Response:
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/console/{tail:.*}", handle)
        with self.assertLogs("aiohttp.access", logging.INFO) as logs:
            server = TestServer(app)
            await server.start_server(access_log_class=PathOnlyAccessLogger)
            async with TestClient(server) as client:
                await client.get(
                    "/console/google/return?code=secret-code&state=secret-state",
                    headers={"Referer": "https://trade.example.com/?code=secret-code"},
                )
        (line,) = logs.output
        self.assertIn("GET /console/google/return 200 ", line)
        self.assertNotIn("secret", line)
        self.assertNotIn("trade.example.com", line)

    async def test_long_path_is_cut(self) -> None:
        """Whoever sends a request chooses the length of its path, and of the line."""
        async def handle(_: web.Request) -> web.Response:
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/console/{tail:.*}", handle)
        with self.assertLogs("aiohttp.access", logging.INFO) as logs:
            server = TestServer(app)
            await server.start_server(access_log_class=PathOnlyAccessLogger)
            async with TestClient(server) as client:
                await client.get("/console/" + "a" * 7991)
        (line,) = logs.output
        self.assertIn("GET /console/" + "a" * 191 + "… (8000 characters) 200 ", line)
        self.assertLess(len(line), 300)

    async def test_path_is_logged_as_it_was_sent(self) -> None:
        """Decoded, a line break in a path would begin a line of its own in the log."""
        async def handle(_: web.Request) -> web.Response:
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/console/{tail:.*}", handle)
        with self.assertLogs("aiohttp.access", logging.INFO) as logs:
            server = TestServer(app)
            await server.start_server(access_log_class=PathOnlyAccessLogger)
            async with TestClient(server) as client:
                await client.get(URL("/console/x%0A2027-01-01%20[INFO]%20made%20up", encoded=True))
        (line,) = logs.output
        self.assertIn("GET /console/x%0A2027-01-01", line)
        self.assertNotIn("\n", line)


class TestAccessLoggerOfTheServer(unittest.IsolatedAsyncioTestCase):
    async def _runner_arguments(self, web_console_enabled: str) -> dict[str, object]:
        env = {"WEB_CONSOLE_ENABLED": web_console_enabled, "CONSOLE_PASSWORD": PASSWORD}
        with patch.dict("os.environ", env), \
             patch("relay_core.routes.web.AppRunner") as runner, \
             patch("relay_core.routes.web.TCPSite") as site:
            runner.return_value.setup = AsyncMock()
            site.return_value.start = AsyncMock()
            await start_api_server([])
        return dict(runner.call_args.kwargs)

    async def test_used_with_the_web_console_on_only(self) -> None:
        self.assertEqual(
            await self._runner_arguments("true"), {"access_log_class": PathOnlyAccessLogger},
        )
        self.assertEqual(await self._runner_arguments("false"), {})
