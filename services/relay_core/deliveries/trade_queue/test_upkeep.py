"""Unit tests for what the trade queue does every minute."""

import contextlib
import dataclasses
import sqlite3
import threading
from collections.abc import Iterator
from unittest.mock import patch

from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.notifiers import OwnedNotifiers
from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.all_owners import EXPIRED_ERROR
from relay_core.deliveries.trade_queue.code_error import CodeErrorDetail
from relay_core.deliveries.trade_queue.limits import (
    LATE_AFTER_S,
    MAX_WAITING_TRADES,
    NEARLY_FULL_WAITING_TRADES,
)
from relay_core.deliveries.trade_queue.notifier_lookup import (
    ReadNotifierSettings,
    StoredNotifierSettings,
)
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    NOW,
    OTHER_OWNER,
    OWNER,
    QueueTestCase,
    RecordingQueuedNotifier,
    make_trade,
    make_trades,
    record_database_work,
    send_failure,
)
from relay_core.deliveries.trade_queue.upkeep import TradeQueueUpkeep
from relay_core.deliveries.trade_queue.worker import OwnerTurnLog
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.google_sheet.record import GoogleSheetRecord
from relay_core.notifier.google_sheet.test_support import make_record as make_sheet_record
from relay_core.notifier.records import row_from_record
from relay_core.owner_id import OwnerId


class _UpkeepTestCase(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.notifier = self.stored.save(RecordingQueuedNotifier("q1"))
        self.turn_log = OwnerTurnLog(self.clock)
        self.upkeep = self.make_upkeep(self.turn_log)


class TestExpiry(_UpkeepTestCase):
    def test_trade_is_deleted_on_time_while_every_worker_is_busy(self) -> None:
        """No worker runs at all here: the upkeep does not need one."""
        key = self.queue(self.notifier, make_trades(30))
        self.clock.advance(7 * DAY_S)
        self.upkeep.run_once()
        row = self.delivery(key)
        self.assertEqual((row["state"], row["last_error"]), ("failed", EXPIRED_ERROR))
        self.assertEqual(self.count_rows("trade_queue_parts"), 0)

    def test_trade_of_a_paused_notifier_is_deleted_on_time(self) -> None:
        self.stored.save(self.notifier, is_enabled=False)
        key = self.queue(self.notifier, make_trades(2))
        self.clock.advance(7 * DAY_S - 1)
        self.upkeep.run_once()
        self.assertEqual(self.delivery(key)["state"], "waiting")
        self.clock.advance(1)
        self.upkeep.run_once()
        self.assertEqual(self.delivery(key)["state"], "failed")

    def test_trade_is_deleted_on_time_when_no_notifier_can_be_read(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.stored.load_error = sqlite3.OperationalError("ZZ-ERROR-MESSAGE")
        self.clock.advance(7 * DAY_S)
        self.upkeep.run_once()
        self.assertEqual(self.delivery(key)["state"], "failed")
        self.assert_nothing_of_a_trade_was_said()

    def test_time_starts_when_the_trade_is_queued_and_nothing_starts_it_again(self) -> None:
        self.notifier.write_errors = [send_failure("refused", "trade")] * 50
        key = self.queue(self.notifier, make_trades(60))
        worker = self.make_worker()
        for _ in range(8):
            self.work_until_idle(worker)
            self.clock.advance(DAY_S - 1)
            self.upkeep.run_once()
            with connect() as conn:
                OwnedTradeQueue(conn, OWNER).try_at_once("q1", now=int(self.clock()))
        self.assertEqual(self.delivery(key)["keep_until"], NOW + 7 * DAY_S)
        self.assertEqual(self.delivery(key)["state"], "failed")

    def test_trade_is_deleted_before_any_notifier_is_read(self) -> None:
        """Reading the notifiers can be slow or fail as a whole: expiry does not wait for it."""
        key = self.queue(self.notifier, make_trades(2))
        self.clock.advance(7 * DAY_S)
        states: list[object] = []

        def record_state() -> None:
            states.append(self.delivery(key)["state"])

        with patch.object(TradeQueueUpkeep, "_apply_stored_notifiers", side_effect=record_state):
            self.upkeep.run_once()
        self.assertEqual(states, ["failed"])

    def test_fewer_days_apply_to_what_already_waits(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.clock.advance(2 * DAY_S)
        self.stored.save(RecordingQueuedNotifier("q1", keep_unsent_days=3))
        self.upkeep.run_once()
        row = self.delivery(key)
        self.assertEqual((row["state"], row["keep_until"]), ("waiting", NOW + 3 * DAY_S))
        self.stored.save(RecordingQueuedNotifier("q1", keep_unsent_days=1))
        self.upkeep.run_once()
        self.assertEqual(self.delivery(key)["state"], "failed")

    def test_more_days_apply_too(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.stored.save(RecordingQueuedNotifier("q1", keep_unsent_days=30))
        self.upkeep.run_once()
        self.clock.advance(20 * DAY_S)
        self.upkeep.run_once()
        row = self.delivery(key)
        self.assertEqual((row["state"], row["keep_until"]), ("waiting", NOW + 30 * DAY_S))

    def test_notifier_changed_to_zero_days_ends_what_waits(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.stored.save(RecordingQueuedNotifier("q1", keep_unsent_days=0))
        self.upkeep.run_once()
        self.assertEqual(self.delivery(key)["state"], "failed")

    def test_trades_of_a_notifier_that_was_deleted_are_ended(self) -> None:
        """A dispatch that still held the old list queued after the deletion."""
        key = self.queue(self.notifier, make_trades(2))
        self.stored.delete(self.notifier)
        self.upkeep.run_once()
        row = self.delivery(key)
        self.assertEqual(
            (row["state"], row["last_error"], row["is_loss_reported"]),
            ("failed", "Notifier was deleted", 1),
        )
        self.assertEqual(self.emails, [])

    def test_one_notifier_that_cannot_be_checked_holds_back_no_other(self) -> None:
        first = self.queue(RecordingQueuedNotifier("broken"), make_trades(2))
        second = self.queue(self.notifier, make_trades(2))
        self.stored.save(RecordingQueuedNotifier("q1", keep_unsent_days=2))
        def read(owner_id: OwnerId, notifier_id: str) -> StoredNotifierSettings | None:
            if notifier_id == "broken":
                raise RuntimeError("ZZ-ERROR-MESSAGE")
            return self.stored.read_settings(owner_id, notifier_id)

        @contextlib.contextmanager
        def open_settings() -> Iterator[ReadNotifierSettings]:
            yield read

        upkeep = TradeQueueUpkeep(
            self.turn_log, open_notifier_settings=open_settings, clock=self.clock,
        )
        upkeep.run_once()
        self.assertEqual(self.delivery(second)["keep_until"], NOW + 2 * DAY_S)
        self.assertEqual(self.delivery(first)["state"], "waiting")
        self.assert_nothing_of_a_trade_was_said()

    def test_step_that_fails_does_not_stop_the_others(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.clock.advance(7 * DAY_S)
        with patch.object(
            TradeQueueUpkeep, "_apply_stored_notifiers", side_effect=RuntimeError("ZZ-ERROR-MESSAGE"),
        ):
            self.upkeep.run_once()
        self.assertEqual(self.delivery(key)["state"], "failed")
        self.assertEqual(len(self.emails), 1)
        self.assert_nothing_of_a_trade_was_said()


class TestEmailsAboutLostTrades(_UpkeepTestCase):
    def test_many_expired_deliveries_give_one_email(self) -> None:
        for number in range(40):
            self.queue(self.notifier, make_trades(3, first=number * 10), delivery_id=f"d{number}")
        self.clock.advance(7 * DAY_S)
        self.upkeep.run_once()
        self.upkeep.run_once()
        [(subject, body)] = self.emails
        self.assertEqual(subject, "[relayport] Notifier q1: 120 trade(s) not delivered")
        self.assertIn("In deliveries:  40", body)
        self.assert_nothing_of_a_trade_was_said()

    def test_next_email_comes_a_day_later_and_covers_everything_since(self) -> None:
        self.queue(self.notifier, make_trades(2), delivery_id="first")
        self.clock.advance(7 * DAY_S)
        self.upkeep.run_once()
        for number in range(3):
            self.clock.advance(3600)
            self.queue(
                RecordingQueuedNotifier("q1", keep_unsent_days=0), make_trades(1, first=50 + number),
                delivery_id=f"later{number}",
            )
            self.upkeep.run_once()
        self.assertEqual(len(self.emails), 1)
        self.clock.advance(DAY_S)
        self.upkeep.run_once()
        self.assertEqual(self.email_subjects()[1], "[relayport] Notifier q1: 3 trade(s) not delivered")
        self.clock.advance(DAY_S)
        self.upkeep.run_once()
        self.assertEqual(len(self.emails), 2)

    def test_email_survives_a_restart_and_is_not_sent_twice(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self.clock.advance(7 * DAY_S)
        self.upkeep.run_once()
        self.make_upkeep().run_once()
        self.assertEqual(len(self.emails), 1)

    def test_email_that_could_not_be_sent_is_tried_again(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self.clock.advance(7 * DAY_S)
        for result in ("failed", "suppressed"):
            self.send_alert.return_value = result
            self.upkeep.run_once()
        self.send_alert.return_value = "sent"
        self.upkeep.run_once()
        self.upkeep.run_once()
        self.assertEqual(self.send_alert.call_count, 3)
        with connect() as conn:
            summary = OwnedTradeQueue(conn, OWNER).summarise_unreported_losses("q1")
        self.assertEqual(summary.delivery_count, 0)

    def test_without_alert_email_the_loss_is_logged_once_and_not_kept_forever(self) -> None:
        self.send_alert.return_value = "not_configured"
        self.queue(self.notifier, make_trades(2))
        self.clock.advance(7 * DAY_S)
        self.upkeep.run_once()
        self.upkeep.run_once()
        self.assertEqual(self.send_alert.call_count, 1)

    def test_part_given_up_is_in_the_email(self) -> None:
        self.notifier.write_errors = [send_failure("no_answer")] * 3
        self.queue(self.notifier, make_trades(30))
        worker = self.make_worker()
        for _ in range(4):
            self.work_until_idle(worker)
            self.clock.advance(3600)
        self.upkeep.run_once()
        self.assertEqual(
            self.email_subjects()[-1], "[relayport] Notifier q1: 25 trade(s) not delivered",
        )

    def test_each_notifier_and_owner_has_its_own_email(self) -> None:
        second = self.stored.save(RecordingQueuedNotifier("q2"))
        others = self.stored.save(RecordingQueuedNotifier("q9", owner_id=OTHER_OWNER))
        for notifier in (self.notifier, second, others):
            self.queue(notifier, make_trades(2))
        self.clock.advance(7 * DAY_S)
        self.upkeep.run_once()
        self.assertEqual(sorted(self.email_subjects()), [
            "[relayport] Notifier q1: 2 trade(s) not delivered",
            "[relayport] Notifier q2: 2 trade(s) not delivered",
        ])
        # The other owner is not the admin: logged, not sent, and not repeated.
        self.assertEqual(
            sum("only the admin has an address" in line for line in self.log_lines), 1,
        )
        self.upkeep.run_once()
        self.assertEqual(
            sum("only the admin has an address" in line for line in self.log_lines), 1,
        )


class TestNearlyFullQueue(_UpkeepTestCase):
    def test_owner_is_told_once_a_day_from_4000_trades(self) -> None:
        self.queue(self.notifier, make_trades(NEARLY_FULL_WAITING_TRADES - 1))
        self.upkeep.run_once()
        self.assertEqual(self.emails, [])
        self.queue(self.notifier, [make_trade(9999)], delivery_id="one-more")
        self.upkeep.run_once()
        self.upkeep.run_once()
        [(subject, body)] = self.emails
        self.assertEqual(subject, "[relayport] 4000 trades are waiting to be written")
        self.assertIn(f"Limit:          {MAX_WAITING_TRADES}", body)
        self.clock.advance(DAY_S)
        self.upkeep.run_once()
        self.assertEqual(self.email_subjects().count(subject), 2)

    def test_trades_of_two_owners_are_not_added_up(self) -> None:
        others = self.stored.save(RecordingQueuedNotifier("q9", owner_id=OTHER_OWNER))
        self.queue(self.notifier, make_trades(2500))
        self.queue(others, make_trades(2500))
        self.upkeep.run_once()
        self.assertEqual(self.emails, [])


class TestLateQueue(_UpkeepTestCase):
    def test_host_is_told_when_a_due_trade_waited_15_minutes(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self.clock.advance(LATE_AFTER_S - 1)
        self.upkeep.run_once()
        self.assertEqual(self.emails, [])
        self.clock.advance(1)
        self.upkeep.run_once()
        self.assertEqual(
            self.email_subjects(),
            ["[relayport] trade queue is late: a due trade has waited 15 minutes"],
        )
        self.assertIn("Owners with late trades: 1", self.emails[0][1])

    def test_backlog_of_an_owner_who_is_being_served_is_not_late(self) -> None:
        self.queue(self.notifier, make_trades(2500))
        worker = self.make_worker()
        upkeep = self.make_upkeep(worker.turn_log)
        for _ in range(40):
            self.clock.advance(60)
            worker.work_once()
            upkeep.run_once()
        self.assertEqual(self.emails, [])
        self.assertEqual(upkeep.find_late_waits_s(), [])

    def test_owner_nobody_serves_is_late_while_another_is_served(self) -> None:
        others = self.stored.save(RecordingQueuedNotifier("q9", owner_id=OTHER_OWNER))
        self.queue(self.notifier, make_trades(2))
        self.queue(others, make_trades(2))
        self.clock.advance(LATE_AFTER_S)
        self.turn_log.record_answer(OTHER_OWNER, int(self.clock()))
        self.assertEqual(self.upkeep.find_late_waits_s(), [LATE_AFTER_S])

    def test_trades_that_wait_for_their_owners_fix_are_not_late(self) -> None:
        self.notifier.write_errors = [send_failure("refused", "destination")] * 9
        self.queue(self.notifier, make_trades(2))
        worker = self.make_worker()
        upkeep = self.make_upkeep(worker.turn_log)
        for delay_s in (60, 300, 900, 3600):
            self.work_until_idle(worker)
            self.clock.advance(delay_s - 1)
            self.assertEqual(upkeep.find_late_waits_s(), [])
            # Due again from now on, not since it was queued.
            self.clock.advance(1)
            self.assertEqual(upkeep.find_late_waits_s(), [])

    def test_trades_are_late_while_the_sandbox_is_down(self) -> None:
        """Every try fails within a minute: that must not look like being served."""
        self.notifier.prepare_errors = [send_failure("not_sent", "server")] * 99
        self.queue(self.notifier, make_trades(2))
        worker = self.make_worker()
        upkeep = self.make_upkeep(worker.turn_log)
        for _ in range(LATE_AFTER_S // 60):
            self.work_until_idle(worker)
            self.clock.advance(60)
        self.assertEqual(upkeep.find_late_waits_s(), [LATE_AFTER_S])

    def test_after_a_start_the_wait_counts_from_the_start(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self.clock.advance(3 * 3600)
        restarted = self.make_upkeep(OwnerTurnLog(self.clock))
        self.assertEqual(restarted.find_late_waits_s(), [])
        self.clock.advance(LATE_AFTER_S)
        self.assertEqual(restarted.find_late_waits_s(), [LATE_AFTER_S])

    def test_paused_notifier_does_not_make_the_queue_late(self) -> None:
        self.stored.save(self.notifier, is_enabled=False)
        self.queue(self.notifier, make_trades(2))
        worker = self.make_worker()
        upkeep = self.make_upkeep(worker.turn_log)
        for _ in range(30):
            self.work_until_idle(worker)
            self.clock.advance(60)
            self.assertEqual(upkeep.find_late_waits_s(), [])


class TestThread(_UpkeepTestCase):
    def test_pass_repeats_until_it_is_stopped(self) -> None:
        passes = threading.Semaphore(0)
        upkeep = TradeQueueUpkeep(
            self.turn_log, open_notifier_settings=self.stored.open_settings, clock=self.clock,
            interval_s=0.01,
        )
        with patch.object(TradeQueueUpkeep, "run_once", side_effect=lambda: passes.release()):
            upkeep.start()
            try:
                for _ in range(3):
                    self.assertTrue(passes.acquire(timeout=5))
                with self.assertRaises(RuntimeError):
                    upkeep.start()
            finally:
                upkeep.stop(5)

    def test_write_ahead_file_is_emptied(self) -> None:
        """While other threads keep the file open, as they do in the relay."""
        wal = self.tmp_dir / "deliveries.sqlite-wal"
        with connect() as kept_open:
            key = self.queue(self.notifier, make_trades(30))
            OwnedTradeQueue(kept_open, OWNER).record_part_written(key, 0, now=NOW)
            self.assertGreater(wal.stat().st_size, 0)
            self.upkeep.run_once()
            self.assertEqual(wal.stat().st_size, 0)


class TestNotifiersOfTheConsoleDb(QueueTestCase):
    """The upkeep as it runs in the product: it reads the stored records, every minute."""

    def setUp(self) -> None:
        super().setUp()
        # "s1" has trades waiting, "s2" only the last error of its code.
        self._store(make_sheet_record("s1", owner_id=OWNER))
        self._store(make_sheet_record("s2", owner_id=OWNER))
        self.key = self.queue(RecordingQueuedNotifier("s1"), make_trades(2))
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).record_code_error("s2", CodeErrorDetail(
                what_failed="The code failed", message="ZZ-CODE-ERROR-TEXT", line=3, stack=(),
                code_lines=(),
            ), try_round=0, now=NOW)
        self.upkeep = TradeQueueUpkeep(OwnerTurnLog(self.clock), clock=self.clock)

    def _store(self, record: GoogleSheetRecord) -> None:
        with connect_console_db() as conn:
            notifiers = OwnedNotifiers(conn, record.owner_id)
            notifiers.delete_notifier(record.id)
            notifiers.insert_notifier(row_from_record(record))

    def _has_code_error(self, notifier_id: str) -> bool:
        with connect() as conn:
            return OwnedTradeQueue(conn, OWNER).find_code_error(notifier_id) is not None

    def test_pass_with_nothing_to_change_builds_no_notifier_and_writes_nothing(self) -> None:
        with patch.object(BaseNotifier, "__init__", return_value=None) as build, \
             record_database_work() as work:
            self.upkeep.run_once()
        build.assert_not_called()
        # One connection for every notifier, and each is read once.
        self.assertEqual(work.count_opened("console.sqlite"), 1)
        self.assertEqual(len(work.find_statements("FROM notifiers WHERE id")), 2)
        self.assertEqual(work.find_statements("UPDATE deliveries SET keep_until"), [])
        self.assertEqual(work.find_statements("SET code_error = NULL"), [])
        self.assertEqual(self.delivery(self.key)["keep_until"], NOW + 7 * DAY_S)
        self.assertTrue(self._has_code_error("s2"))

    def test_step_takes_no_write_lock_with_nothing_to_change(self) -> None:
        with record_database_work() as work:
            self.upkeep._apply_stored_notifiers()
        self.assertEqual(work.write_transaction_count, 0)

    def test_console_db_is_not_opened_when_no_notifier_is_listed(self) -> None:
        with connect() as conn:
            queue = OwnedTradeQueue(conn, OWNER)
            queue.end_deliveries_of_notifier("s1", error="gone", reports_loss=False, now=NOW)
            queue.forget_code_error("s2")
        with record_database_work() as work:
            self.upkeep.run_once()
        self.assertEqual(work.count_opened("console.sqlite"), 0)

    def test_days_of_the_stored_record_are_applied(self) -> None:
        self._store(make_sheet_record("s1", owner_id=OWNER, keep_unsent_days=2))
        self.upkeep.run_once()
        self.assertEqual(self.delivery(self.key)["keep_until"], NOW + 2 * DAY_S)

    def test_error_goes_when_the_stored_record_does_not_save_it(self) -> None:
        self._store(make_sheet_record("s2", owner_id=OWNER, save_last_code_error=False))
        self.upkeep.run_once()
        self.assertFalse(self._has_code_error("s2"))

    def test_error_goes_when_the_stored_record_was_turned_on_since(self) -> None:
        # A second after the error.
        self._store(dataclasses.replace(
            make_sheet_record("s2", owner_id=OWNER), turned_on_at="2027-01-15T08:00:01Z",
        ))
        self.upkeep.run_once()
        self.assertFalse(self._has_code_error("s2"))

    def test_trades_of_a_notifier_that_is_not_stored_any_more_are_ended(self) -> None:
        with connect_console_db() as conn:
            OwnedNotifiers(conn, OWNER).delete_notifier("s1")
        self.upkeep.run_once()
        self.assertEqual(self.delivery(self.key)["state"], "failed")

    def test_another_owners_notifier_with_the_same_id_is_not_read_for_this_one(self) -> None:
        """An id that is another owner's notifier is a deleted one."""
        with connect_console_db() as conn:
            OwnedNotifiers(conn, OWNER).delete_notifier("s1")
        self._store(make_sheet_record("s1", owner_id=OTHER_OWNER, keep_unsent_days=30))
        self.upkeep.run_once()
        self.assertEqual(self.delivery(self.key)["state"], "failed")

    def test_stored_notifier_that_cannot_be_read_holds_back_no_other(self) -> None:
        self._store(make_sheet_record("s2", owner_id=OWNER, save_last_code_error=False))
        with connect_console_db() as conn:
            conn.execute("UPDATE notifiers SET settings = 'ZZ-DAMAGED' WHERE id = 's1'")
            conn.commit()
        self.upkeep.run_once()
        self.assertFalse(self._has_code_error("s2"))
        self.assertEqual(self.delivery(self.key)["state"], "waiting")
        self.assertFalse(any("ZZ-DAMAGED" in line for line in self.log_lines))
