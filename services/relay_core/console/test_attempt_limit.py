"""Unit tests for the limit on how often someone may do something."""

import unittest
from unittest.mock import patch

from relay_core.console import attempt_limit
from relay_core.console.attempt_limit import AttemptLimit


class TestAttemptLimit(unittest.TestCase):
    def test_allows_up_to_the_limit_then_blocks(self) -> None:
        limit = AttemptLimit(max_attempts=5, window_s=900)
        for _ in range(5):
            self.assertEqual(limit.register_attempt("a", now=100.0), 0)
        wait = limit.register_attempt("a", now=100.0)
        self.assertEqual(wait, 900)

    def test_blocked_attempts_do_not_extend_the_wait(self) -> None:
        limit = AttemptLimit(max_attempts=2, window_s=60)
        limit.register_attempt("a", now=0.0)
        limit.register_attempt("a", now=10.0)
        self.assertEqual(limit.register_attempt("a", now=30.0), 30)
        self.assertEqual(limit.register_attempt("a", now=59.0), 1)
        # The first attempt has aged out of the window — one slot is free again.
        self.assertEqual(limit.register_attempt("a", now=60.0), 0)

    def test_keys_are_independent(self) -> None:
        limit = AttemptLimit(max_attempts=1, window_s=60)
        self.assertEqual(limit.register_attempt("a", now=0.0), 0)
        self.assertGreater(limit.register_attempt("a", now=1.0), 0)
        self.assertEqual(limit.register_attempt("b", now=1.0), 0)

    def test_reset_clears_the_count(self) -> None:
        limit = AttemptLimit(max_attempts=1, window_s=60)
        limit.register_attempt("a", now=0.0)
        limit.reset("a")
        self.assertEqual(limit.register_attempt("a", now=1.0), 0)

    def test_reset_of_unknown_key_is_harmless(self) -> None:
        AttemptLimit(max_attempts=1, window_s=60).reset("never-seen")

    @patch.object(attempt_limit, "_MAX_TRACKED_KEYS", 3)
    def test_fails_closed_when_too_many_keys_are_tracked(self) -> None:
        limit = AttemptLimit(max_attempts=5, window_s=60)
        for key in ("a", "b", "c"):
            self.assertEqual(limit.register_attempt(key, now=0.0), 0)
        # A fourth, untracked key is refused...
        self.assertGreater(limit.register_attempt("d", now=1.0), 0)
        # ...known keys keep their own budget...
        self.assertEqual(limit.register_attempt("a", now=1.0), 0)
        # ...and once the window has passed, stale entries make room.
        self.assertEqual(limit.register_attempt("d", now=61.0), 0)


if __name__ == "__main__":
    unittest.main()
