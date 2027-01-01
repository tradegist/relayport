"""Unit tests for when a failing notifier is warned about and paused."""

import unittest
from dataclasses import replace

from relay_core.deliveries.trade_queue.failing_notifiers.rules import (
    FailingNotifier,
    find_failing_notifier,
    is_older_than_turning_on,
    to_epoch,
)
from relay_core.deliveries.trade_queue.store import NotifierQueueState
from relay_core.deliveries.trade_queue.test_support import DAY_S, NOW

_STATE = NotifierQueueState(
    try_round=0, held_until=None, hold_cause=None, hold_failure_count=0, first_failure_at=None,
    last_failure_at=None, failing_since=NOW, last_counted_failure_at=NOW,
    pause_warning_due_since=None,
)


def _failing(
    *, last_failure_at: int | None = NOW, warning_due_since: int | None = None, days: int = 7,
) -> FailingNotifier:
    return FailingNotifier(
        failing_since=NOW, last_counted_failure_at=last_failure_at,
        warning_due_since=warning_due_since, pause_after_days=days,
    )


class TestWarning(unittest.TestCase):
    def test_a_day_before_the_pause_and_not_a_second_sooner(self) -> None:
        for days in (7, 30):
            at = NOW + (days - 1) * DAY_S
            with self.subTest(days=days):
                failing = _failing(last_failure_at=at - 1, days=days)
                self.assertFalse(failing.needs_warning(at - 1))
                self.assertTrue(failing.needs_warning(at))

    def test_none_without_a_failure_in_the_last_day(self) -> None:
        at = NOW + 6 * DAY_S
        self.assertTrue(_failing(last_failure_at=at - DAY_S).needs_warning(at))
        self.assertFalse(_failing(last_failure_at=at - DAY_S - 1).needs_warning(at))
        # Its owner saved it: they may just have repaired it.
        self.assertFalse(_failing(last_failure_at=None).needs_warning(at))

    def test_due_once(self) -> None:
        at = NOW + 6 * DAY_S
        self.assertFalse(_failing(last_failure_at=at, warning_due_since=at).needs_warning(at))

    def test_joins_that_of_another_within_a_day_of_its_own(self) -> None:
        at = NOW + 5 * DAY_S
        self.assertFalse(_failing(last_failure_at=at - 1).can_join_warning(at - 1))
        self.assertTrue(_failing(last_failure_at=at).can_join_warning(at))
        self.assertFalse(_failing(last_failure_at=None).can_join_warning(at))

    def test_outdated_once_the_notifier_keeps_trades_for_longer(self) -> None:
        at = NOW + 6 * DAY_S
        self.assertFalse(_failing(warning_due_since=at).is_warning_outdated(at))
        self.assertTrue(_failing(warning_due_since=at, days=30).is_warning_outdated(at))
        # One that joined another's warning is not.
        joined = NOW + 5 * DAY_S
        self.assertFalse(_failing(warning_due_since=joined).is_warning_outdated(joined))


class TestPause(unittest.TestCase):
    def test_after_its_days_and_not_a_second_sooner(self) -> None:
        for days in (7, 30):
            at = NOW + days * DAY_S
            failing = _failing(last_failure_at=at - 1, warning_due_since=at - DAY_S, days=days)
            with self.subTest(days=days):
                self.assertEqual(failing.pauses_at, at)
                self.assertFalse(failing.must_be_paused(at - 1))
                self.assertTrue(failing.must_be_paused(at))

    def test_a_day_after_the_warning_when_that_came_late(self) -> None:
        """The relay was stopped during the day of the warning."""
        warned = NOW + 9 * DAY_S
        failing = _failing(last_failure_at=warned + DAY_S, warning_due_since=warned)
        self.assertEqual(failing.pauses_at, warned + DAY_S)
        self.assertFalse(failing.must_be_paused(warned + DAY_S - 1))
        self.assertTrue(failing.must_be_paused(warned + DAY_S))

    def test_never_without_a_warning(self) -> None:
        at = NOW + 50 * DAY_S
        failing = _failing(last_failure_at=at)
        self.assertIsNone(failing.pauses_at)
        self.assertFalse(failing.must_be_paused(at))

    def test_never_without_a_failure_in_the_last_day(self) -> None:
        at = NOW + 8 * DAY_S
        failing = _failing(last_failure_at=at - DAY_S, warning_due_since=at - DAY_S)
        self.assertTrue(failing.must_be_paused(at))
        self.assertFalse(failing.must_be_paused(at + 1))
        self.assertFalse(replace(failing, last_counted_failure_at=None).must_be_paused(at))


class TestFindFailingNotifier(unittest.TestCase):
    def test_days_are_seven_or_those_it_keeps_trades_for_if_more(self) -> None:
        for keep_days, after_days in ((0, 7), (1, 7), (7, 7), (8, 8), (30, 30)):
            failing = find_failing_notifier(_STATE, turned_on_at=None, keep_unsent_days=keep_days)
            with self.subTest(keep_days=keep_days):
                self.assertEqual(None if failing is None else failing.pause_after_days, after_days)

    def test_none_when_nothing_failed(self) -> None:
        state = replace(_STATE, failing_since=None)
        self.assertIsNone(find_failing_notifier(state, turned_on_at=None, keep_unsent_days=7))

    def test_failure_from_before_it_was_turned_on_counts_for_nothing(self) -> None:
        turned_on_at = "2027-01-15T08:00:01Z"
        self.assertEqual(to_epoch(turned_on_at), NOW + 1)
        self.assertTrue(is_older_than_turning_on(_STATE, turned_on_at))
        self.assertIsNone(
            find_failing_notifier(_STATE, turned_on_at=turned_on_at, keep_unsent_days=7),
        )
        self.assertIsNotNone(
            find_failing_notifier(
                replace(_STATE, failing_since=NOW + 1), turned_on_at=turned_on_at,
                keep_unsent_days=7,
            ),
        )


if __name__ == "__main__":
    unittest.main()
