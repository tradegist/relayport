"""Unit tests for the turns of the user code sandbox."""

import threading
import unittest

from relay_core.deliveries.trade_queue.code_turns import CodeTurnNotTakenError, CodeTurns
from relay_core.owner_id import OwnerId

_A = OwnerId("a" * 32)
_B = OwnerId("b" * 32)
_C = OwnerId("c" * 32)


class TestCodeTurns(unittest.TestCase):
    def setUp(self) -> None:
        self.turns = CodeTurns()
        self.order: list[str] = []
        self.threads: list[threading.Thread] = []

    def _wait_in_line(self, owner_id: OwnerId, label: str, *, wait_limit_s: float = 5) -> None:
        """Start a thread that takes a turn and records when it had it."""
        waiting_before = len(self.turns._waiting)

        def take() -> None:
            try:
                with self.turns.take_turn(owner_id, wait_limit_s=wait_limit_s):
                    self.order.append(label)
            except CodeTurnNotTakenError:
                self.order.append(f"{label} gave up")

        thread = threading.Thread(target=take)
        self.threads.append(thread)
        thread.start()
        # Until it is in the line: the order of arrival is what is tested.
        for _ in range(1000):
            if len(self.turns._waiting) > waiting_before or not thread.is_alive():
                return
            threading.Event().wait(0.001)
        raise AssertionError("The thread never waited for its turn")

    def _join(self) -> None:
        for thread in self.threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_free_turn_is_taken_at_once(self) -> None:
        with self.turns.take_turn(_A, wait_limit_s=0) as waited_s:
            self.assertLess(waited_s, 1)

    def test_one_at_a_time(self) -> None:
        with self.turns.take_turn(_A, wait_limit_s=1), \
             self.assertRaises(CodeTurnNotTakenError), \
             self.turns.take_turn(_B, wait_limit_s=0.01):
            self.fail("Two turns at once")

    def test_turn_is_given_back_when_the_run_fails(self) -> None:
        with self.assertRaises(RuntimeError), self.turns.take_turn(_A, wait_limit_s=1):
            raise RuntimeError
        with self.turns.take_turn(_B, wait_limit_s=0):
            pass

    def test_owner_with_many_runs_does_not_go_before_everybody_else(self) -> None:
        with self.turns.take_turn(_A, wait_limit_s=1):
            for label in ("a1", "a2", "a3"):
                self._wait_in_line(_A, label)
            self._wait_in_line(_B, "b1")
            self._wait_in_line(_C, "c1")
        self._join()
        self.assertEqual(self.order[:2], ["b1", "c1"])
        self.assertEqual(sorted(self.order[2:]), ["a1", "a2", "a3"])

    def test_owners_that_were_never_served_go_in_the_order_they_came(self) -> None:
        with self.turns.take_turn(_A, wait_limit_s=1):
            self._wait_in_line(_C, "c")
            self._wait_in_line(_B, "b")
        self._join()
        self.assertEqual(self.order, ["c", "b"])

    def test_call_that_gives_up_leaves_the_line(self) -> None:
        with self.turns.take_turn(_A, wait_limit_s=1):
            self._wait_in_line(_B, "b", wait_limit_s=0.02)
            self.threads[0].join(5)
            self._wait_in_line(_C, "c")
        self._join()
        self.assertEqual(self.order, ["b gave up", "c"])
        self.assertEqual(self.turns._waiting, [])

    def test_waiting_time_is_given(self) -> None:
        release = threading.Event()
        waited: list[float] = []

        def hold() -> None:
            with self.turns.take_turn(_A, wait_limit_s=1):
                release.wait(5)

        holder = threading.Thread(target=hold)
        holder.start()
        while not self.turns._is_taken:
            threading.Event().wait(0.001)
        threading.Timer(0.05, release.set).start()
        with self.turns.take_turn(_B, wait_limit_s=5) as waited_s:
            waited.append(waited_s)
        holder.join(5)
        self.assertGreaterEqual(waited[0], 0.04)
