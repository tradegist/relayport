"""Unit tests for the bound on the slow calls that run at once."""

import asyncio
import threading
import unittest

from relay_core.console.call_queue import CallQueue, CallQueueFullError, OwnerCallLimitError
from relay_core.owner_id import OwnerId

_A, _B, _C = OwnerId("a"), OwnerId("b"), OwnerId("c")


class TestCallQueue(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.may_end = threading.Event()
        self.queue = CallQueue(
            max_concurrent=2, max_waiting=1, max_per_owner=2, thread_name_prefix="slow",
        )
        self.addCleanup(self.queue.close)
        self.addCleanup(self.may_end.set)

    def _start(self, owner_id: OwnerId) -> asyncio.Future[bool]:
        return self.queue.start(owner_id, self.may_end.wait, 5)

    async def test_one_user_cannot_take_every_place(self) -> None:
        calls = [self._start(_A), self._start(_A)]
        with self.assertRaises(OwnerCallLimitError):
            self._start(_A)
        calls.append(self._start(_B))
        self.may_end.set()
        await asyncio.gather(*calls)
        self._start(_A)

    async def test_full_for_everyone(self) -> None:
        calls = [self._start(_A), self._start(_A), self._start(_B)]
        with self.assertRaises(CallQueueFullError) as raised:
            self.queue.refuse_if_full(_C)
        # Not because of their own calls.
        self.assertNotIsInstance(raised.exception, OwnerCallLimitError)
        self.may_end.set()
        await asyncio.gather(*calls)
        self.queue.refuse_if_full(_C)

    async def test_failure_gives_the_place_back(self) -> None:
        def fail() -> None:
            raise RuntimeError("boom")

        for _ in range(5):
            with self.assertRaises(RuntimeError):
                await self.queue.start(_A, fail)

    async def test_cancelled_request_keeps_its_place_until_the_call_ends(self) -> None:
        is_running, has_ended = threading.Event(), threading.Event()

        def call() -> None:
            is_running.set()
            self.may_end.wait(5)
            has_ended.set()

        request = self.queue.start(_A, call)
        await asyncio.to_thread(is_running.wait, 5)
        request.cancel()
        self._start(_A)
        with self.assertRaises(CallQueueFullError):
            self._start(_A)
        self.may_end.set()
        self.assertTrue(await asyncio.to_thread(has_ended.wait, 5))

    async def test_threads_are_not_those_of_the_engines(self) -> None:
        names = [
            await self.queue.start(_A, lambda: threading.current_thread().name),
            await asyncio.to_thread(lambda: threading.current_thread().name),
        ]
        self.assertTrue(names[0].startswith("slow"))
        self.assertFalse(names[1].startswith("slow"))
