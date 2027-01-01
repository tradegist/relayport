"""Unit tests for what saving or deleting a notifier does to its waiting trades."""

import os
import time
from unittest.mock import patch

from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.notifier_changes import (
    end_waiting_trades_of_deleted_notifier,
    try_waiting_trades_at_once,
    try_waiting_trades_on_request,
)
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    NOW,
    OTHER_OWNER,
    OWNER,
    QueueTestCase,
    RecordingQueuedNotifier,
    make_trades,
)
from relay_core.deliveries.trade_queue.wake import set_wake_worker, wake_trade_queue
from relay_core.owner_id import OwnerId


class _ChangesTestCase(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.notifier = RecordingQueuedNotifier("q1")
        self.key = self.queue(self.notifier, make_trades(30))
        self.others_key = self.queue(
            RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER), make_trades(2),
        )
        self.woken: list[bool] = []
        set_wake_worker(lambda: self.woken.append(True))
        self.addCleanup(set_wake_worker, None)

    def _unusable_db_path(self) -> str:
        """A path no user can create a file at: its directory is a file."""
        blocker = self.tmp_dir / "not-a-directory"
        blocker.write_text("")
        return str(blocker / "deliveries.sqlite")


class TestSave(_ChangesTestCase):
    def test_waiting_trades_are_due_now_and_the_worker_is_woken(self) -> None:
        self.execute("UPDATE deliveries SET next_attempt_at = ?", (NOW + 6 * 3600,))
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).record_notifier_failure(
                "q1", hold_cause="destination", try_round=0, now=NOW,
            )
        before = int(time.time())
        try_waiting_trades_at_once(OWNER, "q1", keep_unsent_days=None)
        self.assertGreaterEqual(int(str(self.delivery(self.key)["next_attempt_at"])), before)
        self.assertLessEqual(int(str(self.delivery(self.key)["next_attempt_at"])), before + 5)
        with connect() as conn:
            self.assertIsNone(OwnedTradeQueue(conn, OWNER).get_notifier_state("q1").held_until)
        self.assertEqual(self.woken, [True])
        self.assertEqual(self.delivery(self.others_key, OTHER_OWNER)["next_attempt_at"], NOW + 6 * 3600)

    def test_only_turning_it_on_starts_the_count_towards_a_pause_again(self) -> None:
        with connect() as conn:
            for owner_id in (OWNER, OTHER_OWNER):
                OwnedTradeQueue(conn, owner_id).record_counted_failure("q1", try_round=0, now=NOW)

        def failing_since(owner_id: OwnerId) -> int | None:
            with connect() as conn:
                return OwnedTradeQueue(conn, owner_id).get_notifier_state("q1").failing_since

        try_waiting_trades_at_once(OWNER, "q1", keep_unsent_days=None)
        try_waiting_trades_on_request(OWNER, "q1")
        self.assertEqual(failing_since(OWNER), NOW)
        try_waiting_trades_at_once(OWNER, "q1", keep_unsent_days=None, is_turned_on=True)
        self.assertIsNone(failing_since(OWNER))
        self.assertEqual(failing_since(OTHER_OWNER), NOW)

    def test_days_are_applied_to_what_waits(self) -> None:
        try_waiting_trades_at_once(OWNER, "q1", keep_unsent_days=2)
        self.assertEqual(self.delivery(self.key)["keep_until"], NOW + 2 * DAY_S)
        self.assertEqual(self.delivery(self.others_key, OTHER_OWNER)["keep_until"], NOW + 7 * DAY_S)

    def test_notifier_without_waiting_trades_wakes_nobody(self) -> None:
        try_waiting_trades_at_once(OWNER, "another", keep_unsent_days=None)
        self.assertEqual(self.woken, [])

    def test_deliveries_db_that_cannot_be_written_does_not_fail_the_save(self) -> None:
        with patch.dict(os.environ, {"DELIVERIES_DB_PATH": self._unusable_db_path()}):
            try_waiting_trades_at_once(OWNER, "q1", keep_unsent_days=2)
        self.assertTrue(any("tried on schedule" in line for line in self.log_lines))
        self.assertFalse(any("not-a-directory" in line for line in self.log_lines))


class TestTryOnRequest(_ChangesTestCase):
    def _hold_for_hours(self) -> None:
        self.execute("UPDATE deliveries SET next_attempt_at = ?", (NOW + 6 * 3600,))
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).record_notifier_failure(
                "q1", hold_cause="destination", try_round=0, now=NOW,
            )

    def test_waiting_trades_are_due_now_and_the_worker_is_woken(self) -> None:
        self._hold_for_hours()
        before = int(time.time())
        self.assertEqual(try_waiting_trades_on_request(OWNER, "q1"), "trying")
        self.assertGreaterEqual(int(str(self.delivery(self.key)["next_attempt_at"])), before)
        with connect() as conn:
            self.assertIsNone(OwnedTradeQueue(conn, OWNER).get_notifier_state("q1").held_until)
        self.assertEqual(self.woken, [True])
        self.assertEqual(
            self.delivery(self.others_key, OTHER_OWNER)["next_attempt_at"], NOW + 6 * 3600,
        )

    def test_nothing_is_tried_after_a_send_without_an_answer(self) -> None:
        self._hold_for_hours()
        with connect() as conn:
            queue = OwnedTradeQueue(conn, OWNER)
            self.assertTrue(queue.begin_send(
                self.key, 0, seen_unanswered_send_count=0, try_round=0, now=NOW,
            ))
            queue.end_send(self.key, 0, "no_answer")
        self.assertEqual(try_waiting_trades_on_request(OWNER, "q1"), "send_unanswered")
        self.assertEqual(self.delivery(self.key)["next_attempt_at"], NOW + 6 * 3600)
        with connect() as conn:
            self.assertEqual(
                OwnedTradeQueue(conn, OWNER).get_notifier_state("q1").held_until, NOW + 60,
            )
        self.assertEqual(self.woken, [])

    def test_notifier_without_waiting_trades_wakes_nobody(self) -> None:
        self.assertEqual(try_waiting_trades_on_request(OWNER, "another"), "trying")
        self.assertEqual(self.woken, [])

    def test_deliveries_db_that_cannot_be_written_is_said(self) -> None:
        with patch.dict(os.environ, {"DELIVERIES_DB_PATH": self._unusable_db_path()}):
            self.assertEqual(try_waiting_trades_on_request(OWNER, "q1"), "queue_not_writable")
        self.assertTrue(any("on request" in line for line in self.log_lines))
        self.assertFalse(any("not-a-directory" in line for line in self.log_lines))


class TestDeletion(_ChangesTestCase):
    def test_waiting_trades_are_deleted_with_the_notifier_and_nobody_is_told(self) -> None:
        end_waiting_trades_of_deleted_notifier(OWNER, "q1")
        row = self.delivery(self.key)
        self.assertEqual(
            (row["state"], row["lost_trade_count"], row["last_error"], row["is_loss_reported"]),
            ("failed", 30, "Notifier was deleted", 1),
        )
        self.assertEqual(self.parts(self.key), [])
        self.assertEqual(self.count_rows("trade_queue_seen_trades", OWNER), 0)
        self.assertEqual(self.emails, [])

    def test_another_owners_notifier_with_the_same_id_keeps_its_trades(self) -> None:
        end_waiting_trades_of_deleted_notifier(OWNER, "q1")
        self.assertEqual(self.delivery(self.others_key, OTHER_OWNER)["state"], "waiting")
        self.assertEqual(len(self.parts(self.others_key, OTHER_OWNER)), 1)
        self.assertEqual(self.count_rows("trade_queue_seen_trades", OTHER_OWNER), 2)

    def test_part_that_is_being_written_finds_nothing_to_record(self) -> None:
        """The request already left: it cannot be recalled, and nothing counts it."""
        with connect() as conn:
            queue = OwnedTradeQueue(conn, OWNER)
            self.assertTrue(queue.begin_send(
                self.key, 0, seen_unanswered_send_count=0, try_round=0, now=NOW,
            ))
            end_waiting_trades_of_deleted_notifier(OWNER, "q1")
            self.assertFalse(queue.record_part_written(self.key, 0, now=NOW))
            self.assertFalse(queue.begin_send(
                self.key, 1, seen_unanswered_send_count=0, try_round=0, now=NOW,
            ))
        self.assertEqual(self.delivery(self.key)["written_trade_count"], 0)

    def test_deliveries_db_that_cannot_be_written_does_not_fail_the_deletion(self) -> None:
        with patch.dict(os.environ, {"DELIVERIES_DB_PATH": self._unusable_db_path()}):
            end_waiting_trades_of_deleted_notifier(OWNER, "q1")
        self.assertTrue(any("next upkeep pass" in line for line in self.log_lines))


class TestWake(QueueTestCase):
    def test_waking_without_a_worker_does_nothing(self) -> None:
        set_wake_worker(None)
        wake_trade_queue()
