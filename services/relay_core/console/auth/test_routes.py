"""Unit tests for the console API's session endpoints and its auth middleware."""

import asyncio
import json
import os
import time
import unittest
from unittest.mock import patch

from relay_core.console.api import CONSOLE_API_PREFIX
from relay_core.console.auth.middleware import SESSION_COOKIE
from relay_core.console.auth.settings import MAX_PASSWORD_LENGTH
from relay_core.console.auth.sign_in_limits import (
    MAX_LOGIN_ATTEMPTS,
    MAX_SIGN_INS_PER_CLIENT,
    PasswordCheckQueueFullError,
)
from relay_core.console.auth.users import sync_admin_from_env
from relay_core.console.state import CONSOLE_STATE_KEY
from relay_core.console.test_support import (
    CSRF_HEADERS,
    NOTIFIERS_PATH,
    PASSWORD,
    SESSION_PATH,
    ConsoleTestCase,
    create_body,
    login_body,
)
from relay_core.console_db.connection import connect


class TestAuth(ConsoleTestCase):
    async def test_unauthenticated_request_is_rejected(self) -> None:
        resp = await self.client.get(NOTIFIERS_PATH)
        self.assertEqual(resp.status, 401)
        self.assertEqual(await resp.json(), {"error": "Not signed in"})

    async def test_session_cookie_with_a_byte_that_is_not_utf8_is_no_session(self) -> None:
        """No HTTP client sends such a cookie, so the request is written as it is."""
        request = (
            f"GET {NOTIFIERS_PATH} HTTP/1.1\r\nHost: console\r\n".encode()
            + f"Cookie: {SESSION_COOKIE}=".encode() + b"ab\xe9cd\r\nConnection: close\r\n\r\n"
        )
        with self.assertNoLogs(level="ERROR"):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.client.server.port)
            writer.write(request)
            await writer.drain()
            answer = await asyncio.wait_for(reader.read(4096), 5)
            writer.close()
        self.assertEqual(answer.split(b"\r\n", 1)[0], b"HTTP/1.1 401 Unauthorized")
        self.assertIn(b"Not signed in", answer)

    async def test_every_console_route_requires_a_session(self) -> None:
        routes = (
            ("GET", SESSION_PATH), ("DELETE", SESSION_PATH),
            ("GET", NOTIFIERS_PATH), ("POST", NOTIFIERS_PATH), ("POST", f"{NOTIFIERS_PATH}/test"),
            ("GET", f"{NOTIFIERS_PATH}/abc"), ("PATCH", f"{NOTIFIERS_PATH}/abc"),
            ("DELETE", f"{NOTIFIERS_PATH}/abc"), ("POST", f"{NOTIFIERS_PATH}/abc/test"),
            ("GET", f"{CONSOLE_API_PREFIX}/relays"),
            ("GET", f"{CONSOLE_API_PREFIX}/not-a-route"),
        )
        for method, path in routes:
            resp = await self.client.request(method, path, headers=CSRF_HEADERS, json={})
            self.assertEqual(resp.status, 401, f"{method} {path}")

    async def test_bearer_api_token_does_not_open_the_console(self) -> None:
        resp = await self.client.get(
            NOTIFIERS_PATH, headers={"Authorization": "Bearer test-token"},
        )
        self.assertEqual(resp.status, 401)

    async def test_forged_cookie_is_rejected(self) -> None:
        resp = await self.client.get(
            NOTIFIERS_PATH, headers={"Cookie": f"{SESSION_COOKIE}=forged-token"},
        )
        self.assertEqual(resp.status, 401)

    async def test_state_changing_request_without_csrf_header_is_rejected(self) -> None:
        auth = await self._login()
        cookie_only = {"Cookie": auth["Cookie"]}
        resp = await self.client.post(NOTIFIERS_PATH, json=create_body(), headers=cookie_only)
        self.assertEqual(resp.status, 403)
        self.assertEqual(self._stored_count(), 0)

    async def test_login_itself_needs_the_csrf_header(self) -> None:
        resp = await self.client.post(SESSION_PATH, json=login_body())
        self.assertEqual(resp.status, 403)

    async def test_wrong_password(self) -> None:
        resp = await self.client.post(SESSION_PATH, json=login_body("nope"), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 401)
        self.assertEqual(await resp.json(), {"error": "Invalid user name or password"})
        self.assertNotIn(SESSION_COOKIE, resp.cookies)

    async def test_unknown_user_name_answers_like_a_wrong_password(self) -> None:
        """The answer must not tell which names exist."""
        resp = await self.client.post(
            SESSION_PATH, json=login_body(sign_in_name="nobody"), headers=CSRF_HEADERS,
        )
        self.assertEqual(resp.status, 401)
        self.assertEqual(await resp.json(), {"error": "Invalid user name or password"})
        self.assertNotIn(SESSION_COOKIE, resp.cookies)

    async def test_user_name_is_not_case_sensitive(self) -> None:
        await self._login(sign_in_name="  Admin ")

    async def test_user_name_comes_from_console_user(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_USER": "operator"}):
            sync_admin_from_env(now=int(time.time()))
        await self._login(sign_in_name="operator")
        resp = await self.client.post(SESSION_PATH, json=login_body(), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 401)

    async def test_password_alone_is_not_enough(self) -> None:
        resp = await self.client.post(SESSION_PATH, json={"password": PASSWORD}, headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 400)
        self.assertEqual((await resp.json())["fields"], {"signInName": "Field required"})

    async def test_overlong_password_is_refused_before_it_is_hashed(self) -> None:
        with patch("relay_core.console.auth.routes.sign_in") as sign_in:
            resp = await self.client.post(
                SESSION_PATH, json=login_body("x" * (MAX_PASSWORD_LENGTH + 1)), headers=CSRF_HEADERS,
            )
        self.assertEqual(resp.status, 400)
        self.assertIn("password", (await resp.json())["fields"])
        sign_in.assert_not_called()

    async def test_rejected_login_body_does_not_echo_the_password(self) -> None:
        resp = await self.client.post(
            SESSION_PATH, json={"signInName": "", "password": PASSWORD, "extra": 1}, headers=CSRF_HEADERS,
        )
        self.assertEqual(resp.status, 400)
        self.assertNotIn(PASSWORD, await resp.text())

    async def test_login_is_refused_while_too_many_password_checks_are_waiting(self) -> None:
        with patch(
            "relay_core.console.auth.sign_in_limits.PasswordCheckQueue.run",
            side_effect=PasswordCheckQueueFullError,
        ):
            resp = await self.client.post(SESSION_PATH, json=login_body(), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 429)
        self.assertGreater(int(resp.headers["Retry-After"]), 0)
        self.assertNotIn(SESSION_COOKIE, resp.cookies)

    async def test_login_sets_a_locked_down_cookie(self) -> None:
        resp = await self.client.post(SESSION_PATH, json=login_body(), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["authenticated"])
        self.assertEqual(body["userId"], self.admin_owner_id)
        self.assertRegex(body["expiresAt"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

        cookie = resp.cookies[SESSION_COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertTrue(cookie["secure"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertEqual(cookie["path"], "/console")
        self.assertEqual(cookie["max-age"], str(24 * 3600))
        # The token never appears in the response body.
        self.assertNotIn(cookie.value, json.dumps(body))

    async def test_session_endpoint_reports_the_session(self) -> None:
        auth = await self._login()
        resp = await self.client.get(SESSION_PATH, headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertTrue((await resp.json())["authenticated"])

    async def test_logout_ends_the_session(self) -> None:
        auth = await self._login()
        resp = await self.client.delete(SESSION_PATH, headers=auth)
        self.assertEqual(resp.status, 204)
        self.assertEqual(resp.cookies[SESSION_COOKIE].value, "")
        resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
        self.assertEqual(resp.status, 401)

    async def test_restart_with_a_new_password_ends_the_session(self) -> None:
        auth = await self._login()
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "a-brand-new-password"}):
            sync_admin_from_env(now=int(time.time()))
        resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
        self.assertEqual(resp.status, 401)
        resp = await self.client.post(SESSION_PATH, json=login_body(), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 401)
        await self._login("a-brand-new-password")

    async def test_restart_with_the_same_password_keeps_the_session(self) -> None:
        auth = await self._login()
        sync_admin_from_env(now=int(time.time()))
        resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
        self.assertEqual(resp.status, 200)

    async def test_env_is_not_read_after_startup(self) -> None:
        """The users table decides: a password in env that was never synced opens nothing."""
        auth = await self._login()
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "a-brand-new-password"}):
            resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
            self.assertEqual(resp.status, 200)
            resp = await self.client.post(
                SESSION_PATH, json=login_body("a-brand-new-password"), headers=CSRF_HEADERS,
            )
            self.assertEqual(resp.status, 401)

    async def test_session_ends_when_its_user_is_deleted(self) -> None:
        auth = await self._login()
        with connect(self.db_path) as conn:
            conn.execute("DELETE FROM users")
            conn.commit()
        resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
        self.assertEqual(resp.status, 401)

    async def test_expired_session_is_rejected(self) -> None:
        auth = await self._login()
        with patch("relay_core.console.auth.middleware.time.time", return_value=4_102_444_800.0):
            resp = await self.client.get(NOTIFIERS_PATH, headers=auth)
        self.assertEqual(resp.status, 401)

    async def test_empty_password_never_signs_in(self) -> None:
        """Not even against a user row whose stored hash is empty."""
        with connect(self.db_path) as conn:
            conn.execute("UPDATE users SET password_hash = ''")
            conn.commit()
        resp = await self.client.post(SESSION_PATH, json=login_body(""), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 400)
        resp = await self.client.post(SESSION_PATH, json=login_body(), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 401)

    async def test_no_admin_in_the_store_means_nobody_signs_in(self) -> None:
        with connect(self.db_path) as conn:
            conn.execute("DELETE FROM users")
            conn.commit()
        resp = await self.client.post(SESSION_PATH, json=login_body(), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 401)

    async def test_login_is_throttled_after_repeated_failures(self) -> None:
        for _ in range(MAX_LOGIN_ATTEMPTS):
            resp = await self.client.post(SESSION_PATH, json=login_body("nope"), headers=CSRF_HEADERS)
            self.assertEqual(resp.status, 401)
        resp = await self.client.post(SESSION_PATH, json=login_body("nope"), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 429)
        self.assertGreater(int(resp.headers["Retry-After"]), 0)
        # Even the right password waits out the lockout.
        resp = await self.client.post(SESSION_PATH, json=login_body(), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 429)

    async def test_successful_login_resets_the_throttle(self) -> None:
        for _ in range(MAX_LOGIN_ATTEMPTS - 1):
            await self.client.post(SESSION_PATH, json=login_body("nope"), headers=CSRF_HEADERS)
        await self._login()
        for _ in range(MAX_LOGIN_ATTEMPTS - 1):
            resp = await self.client.post(SESSION_PATH, json=login_body("nope"), headers=CSRF_HEADERS)
            self.assertEqual(resp.status, 401)

    async def test_throttle_is_per_client(self) -> None:
        other = {**CSRF_HEADERS, "X-Forwarded-For": "1.2.3.4"}
        for _ in range(MAX_LOGIN_ATTEMPTS):
            await self.client.post(SESSION_PATH, json=login_body("nope"), headers=other)
        blocked = await self.client.post(SESSION_PATH, json=login_body(), headers=other)
        self.assertEqual(blocked.status, 429)
        await self._login()  # a different client is unaffected

    async def test_sign_ins_that_succeed_are_limited_too(self) -> None:
        """A success forgets the failures, not how often the client signed in."""
        for _ in range(MAX_SIGN_INS_PER_CLIENT):
            await self._login()
        resp = await self.client.post(SESSION_PATH, json=login_body(), headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 429)
        self.assertGreater(int(resp.headers["Retry-After"]), 0)
        self.assertNotIn(SESSION_COOKIE, resp.cookies)
        # Another client still signs in.
        other = await self.client.post(
            SESSION_PATH, json=login_body(), headers={**CSRF_HEADERS, "X-Forwarded-For": "1.2.3.4"},
        )
        self.assertEqual(other.status, 200)

    async def test_sign_in_refused_for_their_number_is_not_counted_as_a_failure(self) -> None:
        state = self.client.app[CONSOLE_STATE_KEY]
        for _ in range(MAX_SIGN_INS_PER_CLIENT):
            await self._login()
        for _ in range(MAX_LOGIN_ATTEMPTS + 1):
            resp = await self.client.post(
                SESSION_PATH, json=login_body("nope"), headers=CSRF_HEADERS,
            )
            self.assertEqual(resp.status, 429)
        # Once the count of all sign-ins has room again, the right password works.
        state.sign_in_limit.reset("127.0.0.1")
        await self._login()

    async def test_password_checks_of_a_client_are_queued_under_its_key(self) -> None:
        clients: list[str] = []

        async def record_client(
            queue: object, client: str, *args: object, **kwargs: object,
        ) -> None:
            clients.append(client)
            raise PasswordCheckQueueFullError

        with patch(
            "relay_core.console.auth.sign_in_limits.PasswordCheckQueue.run", new=record_client,
        ):
            await self.client.post(
                SESSION_PATH, json=login_body(),
                headers={**CSRF_HEADERS, "X-Forwarded-For": "1.2.3.4"},
            )
        self.assertEqual(clients, ["1.2.3.4"])

    async def test_malformed_login_body(self) -> None:
        resp = await self.client.post(SESSION_PATH, data="not json", headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 400)
        resp = await self.client.post(SESSION_PATH, json={"pass": "x"}, headers=CSRF_HEADERS)
        self.assertEqual(resp.status, 400)

    async def test_relay_api_auth_is_unchanged(self) -> None:
        resp = await self.client.post("/relays/ibkr/poll/1")
        self.assertEqual(resp.status, 401)
        self.assertEqual(await resp.json(), {"error": "Unauthorized"})


if __name__ == "__main__":
    unittest.main()
