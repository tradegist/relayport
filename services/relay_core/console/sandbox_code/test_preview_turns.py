"""Unit tests for the turns of the previews: who is next, and what a wait that ends leaves."""

import asyncio
import itertools
import time
import unittest

from relay_core.console.sandbox_code.preview_turns import (
    OwnerHasAPreviewError,
    PreviewTurnNotTakenError,
    PreviewTurns,
    TooManyPreviewsWaitError,
)
from relay_core.owner_id import OwnerId

_A, _B, _C, _D = (OwnerId(name * 32) for name in "abcd")


class TestPreviewTurns(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.turns = PreviewTurns(max_waiting=2)
        self.served: list[OwnerId] = []

    async def _wait_for_turn(self, owner_id: OwnerId, wait_limit_s: float = 5) -> None:
        await self.turns.take_turn(owner_id, wait_limit_s=wait_limit_s)
        self.served.append(owner_id)

    def _start(self, owner_id: OwnerId, wait_limit_s: float = 5) -> asyncio.Task[None]:
        return asyncio.get_running_loop().create_task(self._wait_for_turn(owner_id, wait_limit_s))

    async def _let_tasks_run(self) -> None:
        for _ in range(3):
            await asyncio.sleep(0)

    async def test_free_turn_is_taken_at_once(self) -> None:
        await self.turns.take_turn(_A, wait_limit_s=0)
        self.turns.give_back(_A)
        await self.turns.take_turn(_B, wait_limit_s=0)

    async def test_one_at_a_time(self) -> None:
        await self._wait_for_turn(_A)
        waiting = self._start(_B)
        await self._let_tasks_run()
        self.assertEqual(self.served, [_A])
        self.turns.give_back(_A)
        await waiting
        self.assertEqual(self.served, [_A, _B])

    async def test_owner_served_longest_ago_is_next_whoever_asked_first(self) -> None:
        for owner_id in (_B, _C):
            await self._wait_for_turn(owner_id)
            self.turns.give_back(owner_id)
        await self._wait_for_turn(_A)
        # C asks before B, and B was served longer ago.
        later, sooner = self._start(_C), self._start(_B)
        await self._let_tasks_run()
        self.turns.give_back(_A)
        await sooner
        self.turns.give_back(_B)
        await later
        self.assertEqual(self.served, [_B, _C, _A, _B, _C])

    async def test_owner_who_comes_back_at_once_waits_for_those_who_were_not_served(self) -> None:
        await self._wait_for_turn(_A)
        others = [self._start(_B), self._start(_C)]
        await self._let_tasks_run()
        self.turns.give_back(_A)
        await self._let_tasks_run()
        again = self._start(_A)
        await self._let_tasks_run()
        self.turns.give_back(_B)
        await self._let_tasks_run()
        self.turns.give_back(_C)
        await asyncio.gather(*others, again)
        self.assertEqual(self.served, [_A, _B, _C, _A])

    async def test_second_preview_of_an_owner_is_refused_while_one_runs_or_waits(self) -> None:
        await self._wait_for_turn(_A)
        with self.assertRaises(OwnerHasAPreviewError):
            await self.turns.take_turn(_A, wait_limit_s=0)
        waiting = self._start(_B)
        await self._let_tasks_run()
        with self.assertRaises(OwnerHasAPreviewError):
            self.turns.refuse_without_a_place(_B)
        self.turns.give_back(_A)
        await waiting

    async def test_no_more_owners_wait_than_may(self) -> None:
        await self._wait_for_turn(_A)
        waiting = [self._start(_B), self._start(_C)]
        await self._let_tasks_run()
        with self.assertRaises(TooManyPreviewsWaitError):
            await self.turns.take_turn(_D, wait_limit_s=0)
        self.turns.give_back(_A)
        await self._let_tasks_run()
        self.turns.give_back(_B)
        await asyncio.gather(*waiting)

    async def test_turn_that_does_not_come_in_time_leaves_no_place_taken(self) -> None:
        await self._wait_for_turn(_A)
        with self.assertRaises(PreviewTurnNotTakenError):
            await self.turns.take_turn(_B, wait_limit_s=0.01)
        self.turns.refuse_without_a_place(_B)
        # It is not handed a turn it no longer waits for.
        self.turns.give_back(_A)
        await self.turns.take_turn(_C, wait_limit_s=0)

    async def test_wait_that_is_cancelled_leaves_no_place_taken(self) -> None:
        await self._wait_for_turn(_A)
        waiting = self._start(_B)
        await self._let_tasks_run()
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.turns.give_back(_A)
        await self.turns.take_turn(_C, wait_limit_s=0)

    async def test_turn_that_comes_as_the_wait_is_cancelled_goes_to_the_next(self) -> None:
        await self._wait_for_turn(_A)
        gone, next_one = self._start(_B), self._start(_C)
        await self._let_tasks_run()
        # In one go: B is given the turn, and is cancelled before it can use it.
        self.turns.give_back(_A)
        gone.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await gone
        await next_one
        self.assertEqual(self.served, [_A, _C])

    async def test_turn_timeout_and_cancellation_that_meet_in_any_order(self) -> None:
        """Each order, all before the one who waits runs again: the turn has one holder."""
        events = ("turn", "timeout", "cancellation")
        for count in range(1, len(events) + 1):
            for order in itertools.permutations(events, count):
                with self.subTest(order=order):
                    self.turns, self.served = PreviewTurns(max_waiting=2), []
                    await self._assert_turn_has_one_holder_after(order)

    async def _assert_turn_has_one_holder_after(self, order: tuple[str, ...]) -> None:
        # Long enough that a busy machine does not reach it before the events below
        # are set up.
        loop, wait_limit_s = asyncio.get_running_loop(), 0.2
        await self._wait_for_turn(_A)
        before_timeout = loop.time()
        waiting = self._start(_B, wait_limit_s if "timeout" in order else 5)
        await self._let_tasks_run()
        next_one = self._start(_C)
        await self._let_tasks_run()
        # The loop runs what is due in the order of its times, and B after all of it.
        after_timeout = loop.time() + wait_limit_s
        timeout_position = order.index("timeout") if "timeout" in order else len(order)
        for position, event in enumerate(order):
            due_at = (
                before_timeout if position < timeout_position else after_timeout
            ) + position / 1000
            if event == "turn":
                loop.call_at(due_at, self.turns.give_back, _A)
            elif event == "cancellation":
                loop.call_at(due_at, waiting.cancel)
        time.sleep(wait_limit_s + 0.01)
        [outcome] = await asyncio.gather(waiting, return_exceptions=True)
        if "cancellation" in order:
            self.assertIsInstance(outcome, asyncio.CancelledError)
        elif "timeout" in order:
            self.assertIsInstance(outcome, PreviewTurnNotTakenError)
        else:
            self.assertIsNone(outcome)
        if "turn" not in order:
            self.turns.give_back(_A)
        await self._let_tasks_run()
        if order == ("turn",):
            self.assertEqual(self.served, [_A, _B])
            self.turns.give_back(_B)
        await asyncio.wait_for(next_one, 1)
        self.assertEqual(self.served, [_A, _C] if order != ("turn",) else [_A, _B, _C])
        # C holds it, and nobody else does.
        with self.assertRaises(PreviewTurnNotTakenError):
            await self.turns.take_turn(_D, wait_limit_s=0)
        self.turns.give_back(_C)
        await self.turns.take_turn(_D, wait_limit_s=0)

    async def test_giving_back_a_turn_that_is_not_held_changes_nothing(self) -> None:
        await self._wait_for_turn(_A)
        self.turns.give_back(_B)
        with self.assertRaises(OwnerHasAPreviewError):
            self.turns.refuse_without_a_place(_A)
        self.turns.give_back(_A)
        self.turns.give_back(_A)
        await self.turns.take_turn(_B, wait_limit_s=0)
