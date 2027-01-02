"""Unit tests for auth middleware."""

import asyncio
import os
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from relay_core.routes.middlewares import AUTH_PREFIX, auth_middleware


async def _ok_handler(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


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


class TestAuthMiddleware(AioHTTPTestCase):
    """Auth middleware rejects requests when API_TOKEN is empty or wrong."""

    async def get_application(self) -> web.Application:
        app = web.Application(middlewares=[auth_middleware])
        app.router.add_get("/health", _ok_handler)
        app.router.add_get(f"{AUTH_PREFIX}/ibkr/poll/1", _ok_handler)
        return app

    @patch.dict(os.environ, {"API_TOKEN": "test-token"})
    async def test_health_bypasses_auth(self) -> None:
        resp = await self.client.request("GET", "/health")
        self.assertEqual(resp.status, 200)

    @patch.dict(os.environ, {"API_TOKEN": "test-token"})
    async def test_missing_auth_header(self) -> None:
        resp = await self.client.request("GET", f"{AUTH_PREFIX}/ibkr/poll/1")
        self.assertEqual(resp.status, 401)

    @patch.dict(os.environ, {"API_TOKEN": "test-token"})
    async def test_invalid_token(self) -> None:
        resp = await self.client.request(
            "GET", f"{AUTH_PREFIX}/ibkr/poll/1",
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(resp.status, 401)

    @patch.dict(os.environ, {"API_TOKEN": "test-token"})
    async def test_token_with_a_character_outside_ascii_is_refused_like_any_wrong_one(
        self,
    ) -> None:
        with self.assertNoLogs(level="ERROR"):
            resp = await self.client.request(
                "GET", f"{AUTH_PREFIX}/ibkr/poll/1", headers={"Authorization": "Bearer é"},
            )
        self.assertEqual(resp.status, 401)
        self.assertEqual(await resp.json(), {"error": "Unauthorized"})

    @patch.dict(os.environ, {"API_TOKEN": "test-token"})
    async def test_token_with_a_byte_that_is_not_utf8_is_refused_like_any_wrong_one(self) -> None:
        request = (
            f"GET {AUTH_PREFIX}/ibkr/poll/1 HTTP/1.1\r\nHost: relay\r\n".encode()
            + b"Authorization: Bearer \xe9\r\nConnection: close\r\n\r\n"
        )
        with self.assertNoLogs(level="ERROR"):
            status_line = await _send_raw(self.server.port, request)
        self.assertEqual(status_line, b"HTTP/1.1 401 Unauthorized")

    @patch.dict(os.environ, {"API_TOKEN": "valid-token"})
    async def test_valid_token(self) -> None:
        resp = await self.client.request(
            "GET", f"{AUTH_PREFIX}/ibkr/poll/1",
            headers={"Authorization": "Bearer valid-token"},
        )
        self.assertEqual(resp.status, 200)

    @patch.dict(os.environ, {"API_TOKEN": ""})
    async def test_empty_api_token_rejects_all(self) -> None:
        """Empty API_TOKEN must return 500, not silently accept empty Bearer."""
        resp = await self.client.request(
            "GET", f"{AUTH_PREFIX}/ibkr/poll/1",
            headers={"Authorization": "Bearer "},
        )
        self.assertEqual(resp.status, 500)
        body = await resp.json()
        self.assertIn("misconfigured", body["error"])

    @patch.dict(os.environ, {"API_TOKEN": ""})
    async def test_empty_api_token_health_still_works(self) -> None:
        """Health endpoint works even when API_TOKEN is empty."""
        resp = await self.client.request("GET", "/health")
        self.assertEqual(resp.status, 200)


if __name__ == "__main__":
    unittest.main()
