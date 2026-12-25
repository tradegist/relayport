"""Unit tests for the sign-in limits (login throttle, password check queue)."""

import asyncio
import threading
import unittest
from unittest.mock import MagicMock, patch

from relay_core.console.auth import sign_in_limits
from relay_core.console.auth.sign_in_limits import (
    LOGIN_WINDOW_S,
    MAX_LOGIN_ATTEMPTS,
    LoginThrottle,
    PasswordCheckQueue,
    PasswordCheckQueueFullError,
    client_key,
)


class TestPasswordCheckQueue(unittest.IsolatedAsyncioTestCase):
    async def test_returns_the_result_and_passes_arguments(self) -> None:
        queue = PasswordCheckQueue()

        def check(name: str, *, suffix: str) -> str:
            return name + suffix

        self.assertEqual(await queue.run(check, "a", suffix="b"), "ab")

    async def test_runs_at_most_the_configured_number_at_once(self) -> None:
        queue = PasswordCheckQueue(max_concurrent=1, max_waiting=1)
        first_started = threading.Event()
        release = threading.Event()
        running: list[str] = []

        def check(name: str) -> str:
            running.append(name)
            first_started.set()
            release.wait(timeout=5)
            return name

        loop = asyncio.get_running_loop()
        first = loop.create_task(queue.run(check, "first"))
        self.assertTrue(await asyncio.to_thread(first_started.wait, 5))
        second = loop.create_task(queue.run(check, "second"))
        await asyncio.sleep(0)  # let the second take its place in the queue

        # One is running, one is waiting: the second has not started.
        self.assertEqual(running, ["first"])
        # A third finds no room and is refused without running.
        with self.assertRaises(PasswordCheckQueueFullError):
            await queue.run(check, "third")

        release.set()
        self.assertEqual(await asyncio.gather(first, second), ["first", "second"])
        self.assertEqual(running, ["first", "second"])

    async def test_a_finished_check_makes_room(self) -> None:
        queue = PasswordCheckQueue(max_concurrent=1, max_waiting=0)
        for name in ("first", "second"):
            self.assertEqual(await queue.run(str.upper, name), name.upper())

    async def test_a_failed_check_makes_room_too(self) -> None:
        queue = PasswordCheckQueue(max_concurrent=1, max_waiting=0)

        def fail() -> None:
            raise RuntimeError("store unavailable")

        with self.assertRaises(RuntimeError):
            await queue.run(fail)
        self.assertEqual(await queue.run(str.upper, "ok"), "OK")


class TestLoginThrottle(unittest.TestCase):
    def test_allows_up_to_the_limit_then_blocks(self) -> None:
        throttle = LoginThrottle()
        for _ in range(MAX_LOGIN_ATTEMPTS):
            self.assertEqual(throttle.register_attempt("a", now=100.0), 0)
        wait = throttle.register_attempt("a", now=100.0)
        self.assertEqual(wait, LOGIN_WINDOW_S)

    def test_blocked_attempts_do_not_extend_the_lockout(self) -> None:
        throttle = LoginThrottle(max_attempts=2, window_s=60)
        throttle.register_attempt("a", now=0.0)
        throttle.register_attempt("a", now=10.0)
        self.assertEqual(throttle.register_attempt("a", now=30.0), 30)
        self.assertEqual(throttle.register_attempt("a", now=59.0), 1)
        # The first attempt has aged out of the window — one slot is free again.
        self.assertEqual(throttle.register_attempt("a", now=60.0), 0)

    def test_clients_are_independent(self) -> None:
        throttle = LoginThrottle(max_attempts=1, window_s=60)
        self.assertEqual(throttle.register_attempt("a", now=0.0), 0)
        self.assertGreater(throttle.register_attempt("a", now=1.0), 0)
        self.assertEqual(throttle.register_attempt("b", now=1.0), 0)

    def test_reset_clears_the_count(self) -> None:
        throttle = LoginThrottle(max_attempts=1, window_s=60)
        throttle.register_attempt("a", now=0.0)
        throttle.reset("a")
        self.assertEqual(throttle.register_attempt("a", now=1.0), 0)

    def test_reset_of_unknown_client_is_harmless(self) -> None:
        LoginThrottle().reset("never-seen")

    @patch.object(sign_in_limits, "_MAX_TRACKED_CLIENTS", 3)
    def test_fails_closed_when_too_many_clients_are_tracked(self) -> None:
        throttle = LoginThrottle(max_attempts=5, window_s=60)
        for client in ("a", "b", "c"):
            self.assertEqual(throttle.register_attempt(client, now=0.0), 0)
        # A fourth, untracked client is refused...
        self.assertGreater(throttle.register_attempt("d", now=1.0), 0)
        # ...known clients keep their own budget...
        self.assertEqual(throttle.register_attempt("a", now=1.0), 0)
        # ...and once the window has passed, stale entries make room.
        self.assertEqual(throttle.register_attempt("d", now=61.0), 0)


class TestClientKey(unittest.TestCase):
    def _request(self, forwarded: str | None, remote: str | None) -> MagicMock:
        request = MagicMock()
        request.headers = {} if forwarded is None else {"X-Forwarded-For": forwarded}
        request.remote = remote
        return request

    def test_uses_first_forwarded_hop(self) -> None:
        request = self._request("1.2.3.4, inner-proxy", "caddy")
        self.assertEqual(client_key(request), "1.2.3.4")

    def test_falls_back_to_peer(self) -> None:
        self.assertEqual(client_key(self._request(None, "1.2.3.4")), "1.2.3.4")

    def test_unknown_when_nothing_is_available(self) -> None:
        self.assertEqual(client_key(self._request(None, None)), "unknown")


if __name__ == "__main__":
    unittest.main()
