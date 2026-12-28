"""Unit tests for the sign-in limits (client key, password check queue)."""

import asyncio
import threading
import unittest
from unittest.mock import MagicMock

from relay_core.console.auth.sign_in_limits import (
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
