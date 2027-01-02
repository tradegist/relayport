"""Unit tests for the token check and for what a refused request writes in the log."""

import asyncio
import logging
import unittest
import unittest.mock

from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from market_data.routes.app import create_app

_ENV = {"MD_API_TOKEN": "test-token"}
_LOGGER = "market_data.routes.middlewares"


async def _send_raw(port: int | None, request: bytes) -> bytes:
    """Send *request* as it is and return the status line of the answer.

    No HTTP client sends a header with a byte that is not UTF-8.
    """
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    answer = await asyncio.wait_for(reader.read(4096), 5)
    writer.close()
    return answer.split(b"\r\n", 1)[0]


class TestAuthMiddleware(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = unittest.mock.patch.dict("os.environ", _ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_wrong_token(self) -> None:
        async with TestClient(TestServer(create_app())) as client:
            resp = await client.get(
                "/v1/market-data/dividends/upcoming", headers={"Authorization": "Bearer wrong"},
            )
        self.assertEqual(resp.status, 401)

    async def test_token_with_a_character_outside_ascii_is_refused_like_any_wrong_one(
        self,
    ) -> None:
        async with TestClient(TestServer(create_app())) as client:
            with self.assertNoLogs(_LOGGER, level="ERROR"):
                resp = await client.get(
                    "/v1/market-data/dividends/upcoming",
                    headers={"Authorization": "Bearer é"},
                )
        self.assertEqual(resp.status, 401)

    async def test_token_with_a_byte_that_is_not_utf8_is_refused_like_any_wrong_one(self) -> None:
        request = (
            b"GET /v1/market-data/dividends/upcoming HTTP/1.1\r\nHost: market-data\r\n"
            b"Authorization: Bearer \xe9\r\nConnection: close\r\n\r\n"
        )
        async with TestServer(create_app()) as server:
            with self.assertNoLogs(_LOGGER, level="ERROR"):
                status_line = await _send_raw(server.port, request)
        self.assertEqual(status_line, b"HTTP/1.1 401 Unauthorized")

class TestLoggedPath(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = unittest.mock.patch.dict("os.environ", _ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _refused_line(self, path: str) -> str:
        async with TestClient(TestServer(create_app())) as client:
            with self.assertLogs(_LOGGER, logging.WARNING) as logs:
                await client.get(URL(path, encoded=True))
        (line,) = logs.output
        return line

    async def test_path_is_logged_as_it_was_sent(self) -> None:
        """Decoded, a line break in a path would begin a line of its own in the log."""
        line = await self._refused_line("/v1/market-data/x%0A2027-01-01%20[INFO]%20made%20up")
        self.assertIn("GET /v1/market-data/x%0A2027-01-01", line)
        self.assertNotIn("\n", line)

    async def test_long_path_is_cut(self) -> None:
        line = await self._refused_line("/v1/market-data/" + "a" * 7984)
        self.assertIn("/v1/market-data/" + "a" * 184 + "… (8000 characters)", line)
        self.assertLess(len(line), 400)

    async def test_query_is_left_out(self) -> None:
        line = await self._refused_line("/v1/market-data/x?token=SECRET")
        self.assertNotIn("SECRET", line)
