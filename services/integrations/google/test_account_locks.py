"""Unit tests for one operation at a time on a Google account."""

import threading
import unittest

from integrations.google.account_locks import AccountLocks
from integrations.google.errors import GoogleUnavailableError


class TestAccountLocks(unittest.TestCase):
    def test_the_same_account_waits_and_another_does_not(self) -> None:
        locks = AccountLocks()
        entered = threading.Event()

        def enter() -> None:
            with locks.hold("a"):
                entered.set()

        with locks.hold("a"):
            waiting = threading.Thread(target=enter)
            waiting.start()
            with locks.hold("b"):
                pass
            self.assertFalse(entered.wait(0.05))
        self.assertTrue(entered.wait(5))
        waiting.join()

    def test_wait_that_is_too_long_is_given_up(self) -> None:
        locks = AccountLocks()
        with locks.hold("a"):
            with self.assertRaises(GoogleUnavailableError), locks.hold("a", wait_limit_s=0.01):
                self.fail("the lock was held twice")
            self.assertEqual(list(locks._locks), ["a"])
        self.assertEqual(locks._locks, {})

    def test_a_lock_nobody_uses_is_forgotten(self) -> None:
        locks = AccountLocks()
        with self.assertRaises(RuntimeError), locks.hold("a"):
            raise RuntimeError
        self.assertEqual(locks._locks, {})
