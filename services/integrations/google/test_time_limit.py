"""Unit tests for the time that several requests share."""

import unittest
import unittest.mock

from integrations.google.errors import GoogleUnavailableError
from integrations.google.time_limit import TimeLimit


class TestTimeLimit(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 100.0
        patcher = unittest.mock.patch(
            "integrations.google.time_limit.time.monotonic", side_effect=lambda: self.now,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_without_a_limit_a_request_has_its_own(self) -> None:
        limit = TimeLimit(None)
        self.now += 10_000
        self.assertIsNone(limit.left_s())
        self.assertEqual(limit.request_deadline_s(60.0), 60.0)

    def test_request_gets_what_is_left_when_that_is_less(self) -> None:
        limit = TimeLimit(10.0)
        self.assertEqual(limit.request_deadline_s(4.0), 4.0)
        self.now += 7
        self.assertEqual((limit.left_s(), limit.request_deadline_s(4.0)), (3.0, 3.0))

    def test_no_request_begins_once_nothing_is_left(self) -> None:
        limit = TimeLimit(10.0)
        self.now += 10
        with self.assertRaises(GoogleUnavailableError):
            limit.request_deadline_s()
