"""Unit tests for one write at a time to a file."""

import threading
import unittest

from integrations.google.file_turns import MIN_GAP_S, FileTurnNotTakenError, FileTurns


class TestFileTurns(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 100.0
        self.turns = FileTurns(monotonic=lambda: self.now)

    def _is_free(self, file_id: str = "file") -> bool:
        try:
            self.turns.take(file_id, wait_limit_s=0)
        except FileTurnNotTakenError:
            return False
        self.turns.give_back(file_id, has_written=False)
        return True

    def test_file_in_use_is_refused_and_another_is_not(self) -> None:
        self.turns.take("file", wait_limit_s=0)
        self.assertFalse(self._is_free())
        self.assertTrue(self._is_free("other"))
        self.turns.give_back("file", has_written=False)
        self.assertTrue(self._is_free())

    def test_gap_after_a_write_only(self) -> None:
        self.turns.take("file", wait_limit_s=0)
        self.turns.give_back("file", has_written=True)
        self.assertFalse(self._is_free())
        self.now += MIN_GAP_S - 0.01
        self.assertFalse(self._is_free())
        self.now += 0.01
        self.assertTrue(self._is_free())

    def test_who_waits_gets_the_turn_when_it_is_given_back(self) -> None:
        turns = FileTurns()
        turns.take("file", wait_limit_s=0)
        taken = threading.Event()

        def wait_for_it() -> None:
            turns.take("file", wait_limit_s=5)
            taken.set()

        waiting = threading.Thread(target=wait_for_it)
        waiting.start()
        self.assertFalse(taken.wait(0.05))
        turns.give_back("file", has_written=False)
        self.assertTrue(taken.wait(5))
        waiting.join(5)

    def test_files_are_not_remembered(self) -> None:
        for number in range(5):
            self.turns.take(f"file-{number}", wait_limit_s=0)
            self.turns.give_back(f"file-{number}", has_written=True)
        self.now += MIN_GAP_S
        self.assertTrue(self._is_free())
        self.assertEqual((self.turns._held_file_ids, self.turns._last_write_ends), (set(), {}))
