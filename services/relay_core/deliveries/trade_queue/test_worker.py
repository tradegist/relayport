"""Unit tests for the worker of the trade queue."""

import os
import sqlite3
import threading
import unittest
from collections.abc import Sequence
from unittest.mock import patch

from relay_core.deliveries.store import DeliveryKey, connect
from relay_core.deliveries.trade_queue.limits import (
    LAST_RETRY_DELAY_S,
    MAX_ROWS_PER_HOUR,
    MAX_UNANSWERED_SENDS,
    NOT_SENDABLE_RETRY_DELAY_S,
    SERVER_FAILURE_RETRY_DELAY_S,
    UNANSWERED_SEND_DELAYS_S,
)
from relay_core.deliveries.trade_queue.notifier_changes import try_waiting_trades_on_request
from relay_core.deliveries.trade_queue.notifier_lookup import StoredNotifier
from relay_core.deliveries.trade_queue.store import NO_ANSWER_ERROR, OwnedTradeQueue, SendEnd
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    IBKR,
    NOW,
    OTHER_OWNER,
    OTHER_RELAY,
    OWNER,
    OWNER_DETAIL,
    QueueTestCase,
    RecordingQueuedNotifier,
    make_trade,
    make_trades,
    record_database_work,
    send_failure,
)
from relay_core.deliveries.trade_queue.worker import (
    DEBUG_INBOX_OFF_ERROR,
    NOT_QUEUED_NOTIFIER_ERROR,
    ThreadWakes,
)
from relay_core.notifier.queued_notifier import (
    FailureCause,
    PartMustWaitError,
    QueuedSendError,
    QueuedTrade,
    WritePlace,
)
from relay_core.notifier.webhook.notifier import WebhookConfig, WebhookNotifier
from relay_core.owner_id import OwnerId


def _order_ids(first: int, count: int) -> list[str]:
    return [f"ORD{number}" for number in range(first, first + count)]


class _WorkerTestCase(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.notifier = self.stored.save(RecordingQueuedNotifier("q1"))
        self.worker = self.make_worker()

    def _notifier_state(self, notifier_id: str = "q1", owner_id: OwnerId = OWNER) -> object:
        with connect() as conn:
            return OwnedTradeQueue(conn, owner_id).get_notifier_state(notifier_id)


class TestWritingParts(_WorkerTestCase):
    def test_nothing_to_do(self) -> None:
        self.assertFalse(self.worker.work_once())

    def test_one_part_per_turn_in_order(self) -> None:
        key = self.queue(self.notifier, make_trades(60))
        self.assertTrue(self.worker.work_once())
        self.assertEqual(self.notifier.written, [_order_ids(1, 25)])
        row = self.delivery(key)
        self.assertEqual((row["state"], row["written_trade_count"]), ("waiting", 25))
        self.assertEqual(self.work_until_idle(self.worker), 2)
        self.assertEqual(self.notifier.written_order_ids, _order_ids(1, 60))
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_trade_is_deleted_as_soon_as_it_is_written(self) -> None:
        key = self.queue(self.notifier, make_trades(30))
        self.worker.work_once()
        self.assertEqual([part["trade_count"] for part in self.parts(key)], [5])
        self.worker.work_once()
        self.assertEqual(self.count_rows("trade_queue_parts"), 0)

    def test_oldest_delivery_first(self) -> None:
        self.queue(self.notifier, [make_trade(1)], delivery_id="first")
        self.clock.advance(5)
        self.queue(self.notifier, [make_trade(2)], delivery_id="second")
        self.work_until_idle(self.worker)
        self.assertEqual(self.notifier.written_order_ids, ["ORD1", "ORD2"])

    def test_hundreds_of_trades_stopped_halfway_and_started_again(self) -> None:
        key = self.queue(self.notifier, make_trades(300))
        for _ in range(5):
            self.worker.work_once()
        self.assertEqual(self.delivery(key)["written_trade_count"], 125)
        # A new worker, as after a restart: nothing in memory survives.
        restarted = self.make_worker()
        self.work_until_idle(restarted)
        self.assertEqual(self.notifier.written_order_ids, _order_ids(1, 300))
        row = self.delivery(key)
        self.assertEqual(
            (row["state"], row["written_trade_count"], row["lost_trade_count"]),
            ("delivered", 300, 0),
        )

    def test_notifier_is_read_as_it_is_stored_for_each_part(self) -> None:
        self.queue(self.notifier, make_trades(50))
        self.worker.work_once()
        corrected = self.stored.save(RecordingQueuedNotifier("q1"))
        self.worker.work_once()
        self.assertEqual(self.notifier.written, [_order_ids(1, 25)])
        self.assertEqual(corrected.written, [_order_ids(26, 25)])

    def test_trades_come_with_their_broker_and_relay(self) -> None:
        seen: list[QueuedTrade] = []
        self.notifier.before_write = seen.extend
        self.queue(self.notifier, [make_trade(1)], relay_id=OTHER_RELAY)
        self.worker.work_once()
        self.assertEqual((seen[0].broker, seen[0].relay_id), ("ibkr", OTHER_RELAY))
        self.assertEqual(seen[0].trade, make_trade(1))

    def test_nothing_of_a_trade_is_logged(self) -> None:
        self.queue(self.notifier, make_trades(30))
        self.work_until_idle(self.worker)
        self.assertTrue(any("written by notifier q1" in line for line in self.log_lines))
        self.assert_nothing_of_a_trade_was_said()


class TestFailures(_WorkerTestCase):
    def test_refused_part_is_tried_again_on_the_schedule(self) -> None:
        self.notifier.write_errors = [send_failure("refused", "trade")] * 6
        key = self.queue(self.notifier, make_trades(2))
        waits = []
        for _ in range(6):
            self.assertTrue(self.worker.work_once())
            self.assertFalse(self.worker.work_once())
            wait_s = int(str(self.delivery(key)["next_attempt_at"])) - int(self.clock())
            waits.append(wait_s)
            self.clock.advance(wait_s - 1)
            self.assertFalse(self.worker.work_once())
            self.clock.advance(1)
        self.assertEqual(waits, [60, 300, 900, 3600, 21600, 21600])
        self.worker.work_once()
        self.assertEqual(self.notifier.written, [["ORD1", "ORD2"]])
        row = self.delivery(key)
        self.assertEqual((row["state"], row["failure_count"]), ("delivered", 6))

    def test_failure_of_one_trade_lets_the_notifiers_others_go_on(self) -> None:
        self.notifier.write_errors = [send_failure("refused", "trade")]
        failing = self.queue(self.notifier, [make_trade(1)], delivery_id="first")
        self.clock.advance(1)
        other = self.queue(self.notifier, [make_trade(2)], delivery_id="second")
        self.work_until_idle(self.worker)
        self.assertEqual(self.delivery(failing)["state"], "waiting")
        self.assertEqual(self.delivery(other)["state"], "delivered")

    def test_failure_of_the_destination_holds_every_trade_of_the_notifier(self) -> None:
        self.notifier.write_errors = [send_failure("refused", "destination")]
        self.queue(self.notifier, [make_trade(1)], delivery_id="first")
        self.queue(self.notifier, [make_trade(2)], delivery_id="second")
        self.assertEqual(self.work_until_idle(self.worker), 1)
        self.assertEqual(len(self.notifier.write_attempts), 1)
        self.clock.advance(59)
        self.assertFalse(self.worker.work_once())
        self.clock.advance(1)
        self.work_until_idle(self.worker)
        self.assertEqual(sorted(self.notifier.written_order_ids), ["ORD1", "ORD2"])

    def test_code_that_fails_as_a_whole_does_not_use_a_run_per_part(self) -> None:
        self.notifier.prepare_errors = [send_failure("not_sent", "code")]
        self.queue(self.notifier, make_trades(200))
        self.assertEqual(self.work_until_idle(self.worker), 1)
        self.assertEqual(len(self.notifier.prepared), 1)

    def test_failure_of_the_destination_is_tried_after_the_notifiers_own_delay(self) -> None:
        """Not after the long delay the delivery reached with failures of its own."""
        self.notifier.write_errors = [
            *[send_failure("refused", "trade")] * 4, send_failure("refused", "destination"),
        ]
        key = self.queue(self.notifier, make_trades(2))
        for _ in range(4):
            self.worker.work_once()
            self.clock.now = float(str(self.delivery(key)["next_attempt_at"]))
        self.worker.work_once()
        self.assertEqual(len(self.notifier.write_attempts), 5)
        self.clock.advance(59)
        self.assertFalse(self.worker.work_once())
        self.clock.advance(1)
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_success_ends_the_notifiers_run_of_failures(self) -> None:
        self.notifier.write_errors = [send_failure("refused", "destination")] * 2
        self.queue(self.notifier, [make_trade(1)], delivery_id="first")
        self.worker.work_once()
        self.clock.advance(60)
        self.worker.work_once()
        self.clock.advance(300)
        self.worker.work_once()
        self.assertEqual(self.notifier.written_order_ids, ["ORD1"])
        self.notifier.write_errors = [send_failure("refused", "destination")]
        self.queue(self.notifier, [make_trade(2)], delivery_id="second")
        self.worker.work_once()
        with connect() as conn:
            state = OwnedTradeQueue(conn, OWNER).get_notifier_state("q1")
        self.assertEqual(
            (state.hold_failure_count, state.held_until), (1, int(self.clock()) + 60),
        )

    def test_failure_of_one_notifier_does_not_hold_another(self) -> None:
        self.notifier.write_errors = [send_failure("refused", "destination")]
        healthy = self.stored.save(RecordingQueuedNotifier("q2"))
        self.queue(self.notifier, [make_trade(1)])
        self.queue(healthy, [make_trade(1)])
        self.work_until_idle(self.worker)
        self.assertEqual(healthy.written_order_ids, ["ORD1"])

    def test_server_failure_is_the_hosts(self) -> None:
        self.notifier.prepare_errors = [
            send_failure("not_sent", "server", reason="Sandbox unreachable"),
        ]
        key = self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        row = self.delivery(key)
        self.assertEqual((row["failure_count"], row["last_error"], row["next_attempt_at"]), (
            0, None, NOW,
        ))
        self.assertEqual(self.email_subjects(), [
            "[relayport] trade queue: writes fail because of a problem on the server "
            "(Sandbox unreachable)",
        ])
        self.clock.advance(SERVER_FAILURE_RETRY_DELAY_S - 1)
        self.assertFalse(self.worker.work_once())
        self.clock.advance(1)
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_send_that_never_left_is_not_counted_as_unanswered(self) -> None:
        self.notifier.write_errors = [send_failure("not_sent", "destination")] * 5
        key = self.queue(self.notifier, make_trades(2))
        for _ in range(5):
            self.worker.work_once()
            self.assertEqual(self.parts(key)[0]["unanswered_send_count"], 0)
            self.clock.advance(DAY_S // 4)
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_part_is_given_up_after_three_sends_without_an_answer(self) -> None:
        self.notifier.write_errors = [send_failure("no_answer", "trade")] * 3
        key = self.queue(self.notifier, make_trades(60))
        for expected_count in (1, 2):
            self.worker.work_once()
            self.assertEqual(self.parts(key)[0]["unanswered_send_count"], expected_count)
            self.clock.advance(3600)
        self.worker.work_once()
        self.assertEqual([part["part_number"] for part in self.parts(key)], [1, 2])
        self.clock.advance(DAY_S)
        self.work_until_idle(self.worker)
        row = self.delivery(key)
        self.assertEqual(
            (row["state"], row["written_trade_count"], row["lost_trade_count"]),
            ("failed", 35, 25),
        )
        self.assertEqual((row["last_error"], row["is_resent_by_engine"]), (NO_ANSWER_ERROR, 0))
        self.assertEqual(len(self.notifier.write_attempts), MAX_UNANSWERED_SENDS + 2)
        self.assertEqual(self.notifier.written, [_order_ids(26, 25), _order_ids(51, 10)])

    def test_sends_without_an_answer_are_spread_over_more_than_an_hour(self) -> None:
        causes: tuple[FailureCause, ...] = ("trade", "destination", "server")
        for cause in causes:
            with self.subTest(cause=cause):
                notifier = self.stored.save(RecordingQueuedNotifier(f"q-{cause}"))
                notifier.write_errors = [send_failure("no_answer", cause)] * 2
                key = self.queue(notifier, make_trades(2), delivery_id=f"d-{cause}")
                for delay_s in UNANSWERED_SEND_DELAYS_S:
                    self.worker.work_once()
                    self.clock.advance(delay_s - 1)
                    self.assertFalse(self.worker.work_once())
                    self.clock.advance(1)
                self.assertEqual(len(notifier.write_attempts), 2)
                self.worker.work_once()
                self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_destination_that_does_not_answer_for_some_minutes_loses_no_trade(self) -> None:
        outage_ends_at = self.clock.now + 7 * 60

        def answer_nothing_during_the_outage(_part: object) -> None:
            if self.clock.now < outage_ends_at:
                self.notifier.write_errors.append(send_failure("no_answer", "destination"))

        self.notifier.before_write = answer_nothing_during_the_outage
        key = self.queue(self.notifier, make_trades(2))
        while self.clock.now < outage_ends_at:
            self.worker.work_once()
            self.clock.advance(30)
        for _ in range(8):
            self.worker.work_once()
            self.clock.advance(15 * 60)
        row = self.delivery(key)
        self.assertEqual((row["state"], row["lost_trade_count"]), ("delivered", 0))
        self.assertEqual(self.notifier.written_order_ids, _order_ids(1, 2))

    def test_longer_wait_of_the_schedule_is_kept_after_a_send_without_an_answer(self) -> None:
        # Five failures in a row: the schedule is at six hours.
        self.notifier.write_errors = [
            *[send_failure("refused", "trade")] * 4, send_failure("no_answer", "trade"),
        ]
        key = self.queue(self.notifier, make_trades(2))
        for _ in range(4):
            self.worker.work_once()
            self.clock.advance(DAY_S)
        self.worker.work_once()
        self.clock.advance(LAST_RETRY_DELAY_S - 1)
        self.assertFalse(self.worker.work_once())
        self.clock.advance(1)
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_an_answer_between_two_silences_starts_the_count_again(self) -> None:
        self.notifier.write_errors = [
            send_failure("no_answer"), send_failure("no_answer"), send_failure("refused"),
            send_failure("no_answer"), send_failure("no_answer"),
        ]
        key = self.queue(self.notifier, make_trades(2))
        counts = []
        for _ in range(5):
            self.worker.work_once()
            counts.append(self.parts(key)[0]["unanswered_send_count"])
            self.clock.advance(DAY_S // 4)
        self.assertEqual(counts, [1, 2, 0, 1, 2])
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_unexpected_error_while_writing_counts_as_no_answer(self) -> None:
        self.notifier.write_errors = [RuntimeError("ZZ-ERROR-MESSAGE bug")]
        key = self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        self.assertEqual(self.parts(key)[0]["unanswered_send_count"], 1)
        self.assertEqual(self.delivery(key)["last_error"], "RuntimeError")
        self.assert_nothing_of_a_trade_was_said()

    def test_unexpected_error_while_preparing_counts_as_not_sent(self) -> None:
        self.notifier.prepare_errors = [RuntimeError("ZZ-ERROR-MESSAGE bug")]
        key = self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        self.assertEqual(self.parts(key)[0]["unanswered_send_count"], 0)
        self.assertEqual(self.delivery(key)["failure_count"], 1)
        self.assertEqual(self.notifier.write_attempts, [])

    def test_failure_that_can_be_tried_at_once_is_once(self) -> None:
        ended = QueuedSendError(
            "token ended", reason="HTTP 401", outcome="refused", cause="destination",
            can_retry_now=True,
        )
        counts: list[object] = []
        key = self.queue(self.notifier, make_trades(2))
        self.notifier.before_write = lambda _part: counts.append(
            self.parts(key)[0]["unanswered_send_count"],
        )
        self.notifier.write_errors = [ended, ended]
        self.worker.work_once()
        self.assertEqual(len(self.notifier.write_attempts), 2)
        self.assertEqual(self.delivery(key)["failure_count"], 1)
        # "About to send" was committed before each of them.
        self.assertEqual(counts, [1, 1])
        self.clock.advance(60)
        self.notifier.write_errors = [ended]
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_part_without_an_answer_is_never_tried_at_once(self) -> None:
        self.notifier.write_errors = [QueuedSendError(
            "x", reason="x", outcome="no_answer", cause="destination", can_retry_now=True,
        )]
        self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        self.assertEqual(len(self.notifier.write_attempts), 1)

    def test_part_is_released_once_whatever_happens(self) -> None:
        errors: list[Exception] = [
            send_failure("refused"), send_failure("no_answer"), RuntimeError("bug"),
        ]
        key = self.queue(self.notifier, make_trades(2))
        for error in errors:
            self.notifier.write_errors = [error]
            self.worker.work_once()
            self.assertEqual(self.notifier.held_part_count, 0)
            self.clock.advance(DAY_S // 4)
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["state"], "delivered")
        self.assertEqual(self.notifier.held_part_count, 0)

    def test_failure_the_notifier_reported_itself_is_not_emailed_again(self) -> None:
        self.notifier.prepare_errors = [QueuedSendError(
            "x", reason="Google: HTTP 401", outcome="not_sent", cause="server",
            is_reported=True,
        )]
        self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        self.assertEqual(self.emails, [])

    def test_other_failure_after_a_reported_one_is_emailed(self) -> None:
        self.notifier.prepare_errors = [QueuedSendError(
            "x", reason="Google access ended", outcome="not_sent", cause="destination",
            is_reported=True,
        )]
        self.notifier.write_errors = [send_failure("refused", "destination")] * 2
        self.queue(self.notifier, make_trades(2))
        for expected_count in (0, 1, 1):
            self.worker.work_once()
            self.assertEqual(len(self.emails), expected_count)
            self.clock.advance(3600)

    def test_part_that_must_wait_is_not_a_failure(self) -> None:
        self.notifier.prepare_errors = [PartMustWaitError(12.5)]
        key = self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["failure_count"], 0)
        with connect() as conn:
            state = OwnedTradeQueue(conn, OWNER).get_notifier_state("q1")
        self.assertEqual(
            (state.held_until, state.hold_cause, state.hold_failure_count), (NOW + 13, "turn", 0),
        )
        self.assertEqual(self.parts(key)[0]["unanswered_send_count"], 0)
        self.assertEqual(self.emails, [])
        self.clock.advance(13)
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_owner_is_told_of_the_first_failure_only(self) -> None:
        self.notifier.write_errors = [send_failure("refused", "destination")] * 3
        self.queue(self.notifier, make_trades(2))
        for _ in range(3):
            self.worker.work_once()
            self.clock.advance(3600)
        self.assertEqual(
            self.email_subjects(), ["[relayport] Notifier q1: a trade could not be written"],
        )
        self.assertIn("None of its trades is written", self.emails[0][1])

    def test_owner_without_an_address_gets_no_email(self) -> None:
        others = self.stored.save(RecordingQueuedNotifier(
            "q9", owner_id=OTHER_OWNER, write_errors=[send_failure()],
        ))
        self.queue(others, make_trades(2))
        self.worker.work_once()
        self.assertEqual(self.emails, [])
        self.assertTrue(any("only the admin has an address" in line for line in self.log_lines))

    def test_owners_detail_is_stored_and_nothing_of_it_is_said(self) -> None:
        self.notifier.write_errors = [send_failure("refused", "code")]
        key = self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        with connect() as conn:
            self.assertEqual(OwnedTradeQueue(conn, OWNER).get_error_detail(key), OWNER_DETAIL)
        self.assertEqual(self.delivery(key)["last_error"], "HTTP 503")
        self.assertTrue(any("HTTP 503" in line for line in self.log_lines))
        self.assert_nothing_of_a_trade_was_said()


class TestNotifierThatChanged(_WorkerTestCase):
    def test_paused_notifier_keeps_its_trades(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.stored.save(self.notifier, is_enabled=False)
        self.assertEqual(self.work_until_idle(self.worker), 1)
        self.assertEqual(self.notifier.prepared, [])
        row = self.delivery(key)
        self.assertEqual(
            (row["state"], row["failure_count"], row["next_attempt_at"]),
            ("waiting", 0, NOW + NOT_SENDABLE_RETRY_DELAY_S),
        )
        self.assertEqual(self.emails, [])

    def test_trades_are_written_when_it_is_turned_on_again(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.stored.save(self.notifier, is_enabled=False)
        self.work_until_idle(self.worker)
        self.stored.save(self.notifier, is_enabled=True)
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).try_at_once("q1", now=int(self.clock()))
        self.work_until_idle(self.worker)
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_deleted_notifier_has_its_trades_ended_without_an_email(self) -> None:
        key = self.queue(self.notifier, make_trades(30))
        self.stored.delete(self.notifier)
        self.assertEqual(self.work_until_idle(self.worker), 1)
        row = self.delivery(key)
        self.assertEqual(
            (row["state"], row["lost_trade_count"], row["last_error"], row["is_loss_reported"]),
            ("failed", 30, "Notifier was deleted", 1),
        )
        self.assertEqual(self.count_rows("trade_queue_parts"), 0)
        self.assertEqual(self.count_rows("trade_queue_seen_trades"), 0)
        self.assertEqual(self.emails, [])

    def test_another_owners_notifier_with_the_same_id_is_not_used(self) -> None:
        """The loader is asked for the row's owner: an id alone finds nothing."""
        others = RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER)
        key = self.queue(others, make_trades(2))
        self.work_until_idle(self.worker)
        self.assertEqual(self.notifier.prepared, [])
        self.assertEqual(self.delivery(key, OTHER_OWNER)["last_error"], "Notifier was deleted")

    def test_relay_removed_from_the_notifier_keeps_its_trades(self) -> None:
        removed = self.queue(self.notifier, [make_trade(1)], relay_id=OTHER_RELAY)
        self.clock.advance(1)
        kept = self.queue(self.notifier, [make_trade(2)], relay_id=IBKR)
        self.stored.save(self.notifier, relay_ids=(IBKR,))
        self.work_until_idle(self.worker)
        self.assertEqual(self.notifier.written_order_ids, ["ORD2"])
        self.assertEqual(self.delivery(kept)["state"], "delivered")
        row = self.delivery(removed)
        self.assertEqual((row["state"], row["failure_count"]), ("waiting", 0))

    def test_relay_put_back_gets_its_trades_written(self) -> None:
        removed = self.queue(self.notifier, [make_trade(1)], relay_id=OTHER_RELAY)
        self.stored.save(self.notifier, relay_ids=(IBKR,))
        self.work_until_idle(self.worker)
        self.stored.save(self.notifier, relay_ids=None)
        self.clock.advance(NOT_SENDABLE_RETRY_DELAY_S)
        self.work_until_idle(self.worker)
        self.assertEqual(self.delivery(removed)["state"], "delivered")

    def test_notifier_that_does_not_use_the_queue_has_its_rows_ended(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        webhook = WebhookNotifier(
            WebhookConfig(url="https://example.com/hook", secret=""),
            instance_label="q1", owner_id=OWNER,
        )
        with patch.object(
            self.stored, "_stored",
            {(OWNER, "q1"): StoredNotifier(notifier=webhook, is_enabled=True, relay_ids=None)},
        ):
            self.work_until_idle(self.worker)
        self.assertEqual(self.delivery(key)["last_error"], NOT_QUEUED_NOTIFIER_ERROR)
        self.assertEqual(self.emails, [])

    def test_notifier_that_cannot_be_looked_up_is_tried_a_minute_later(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.stored.load_error = sqlite3.OperationalError("ZZ-ERROR-MESSAGE /a/path")
        self.assertEqual(self.work_until_idle(self.worker), 1)
        self.assertEqual(self.delivery(key)["state"], "waiting")
        self.stored.load_error = None
        self.clock.advance(SERVER_FAILURE_RETRY_DELAY_S)
        self.work_until_idle(self.worker)
        self.assertEqual(self.delivery(key)["state"], "delivered")
        self.assert_nothing_of_a_trade_was_said()

    def test_save_during_an_attempt_is_not_undone_by_its_failure(self) -> None:
        def save_meanwhile(_trades: Sequence[QueuedTrade]) -> None:
            with connect() as conn:
                OwnedTradeQueue(conn, OWNER).try_at_once("q1", now=int(self.clock()))

        self.notifier.before_write = save_meanwhile
        self.notifier.write_errors = [send_failure("refused", "destination")]
        key = self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["next_attempt_at"], NOW)
        self.notifier.before_write = None
        self.worker.work_once()
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_part_that_cannot_be_read_is_lost_and_the_others_go_on(self) -> None:
        key = self.queue(self.notifier, make_trades(60))
        self.execute(
            "UPDATE trade_queue_parts SET trades = substr(trades, 1, 40) || 'AAAA'"
            " WHERE part_number = 1",
        )
        self.work_until_idle(self.worker)
        row = self.delivery(key)
        self.assertEqual(
            (row["state"], row["written_trade_count"], row["lost_trade_count"]),
            ("failed", 35, 25),
        )
        self.assertEqual(row["last_error"], "Stored trades cannot be read")
        self.assertEqual(self.notifier.written, [_order_ids(1, 25), _order_ids(51, 10)])

    def test_delivery_whose_time_is_up_is_not_written(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.clock.advance(7 * DAY_S)
        self.assertFalse(self.worker.work_once())
        self.assertEqual(self.notifier.prepared, [])
        self.assertEqual(self.delivery(key)["state"], "waiting")

    def test_delivery_whose_time_is_up_does_not_hold_up_the_next_one(self) -> None:
        """Expiry has not ended it yet: the worker goes on with what can still be written."""
        short = self.stored.save(RecordingQueuedNotifier("q1", keep_unsent_days=1))
        self.queue(short, [make_trade(1)], delivery_id="out-of-time")
        self.clock.advance(DAY_S)
        live = self.queue(short, [make_trade(2)], delivery_id="live")
        self.work_until_idle(self.worker)
        self.assertEqual(short.written_order_ids, ["ORD2"])
        self.assertEqual(self.delivery(live)["state"], "delivered")

    def test_part_another_sender_began_is_not_written(self) -> None:
        key = self.queue(self.notifier, make_trades(2))

        class _OvertakenNotifier(RecordingQueuedNotifier):
            def prepare_part(
                self, trades: Sequence[QueuedTrade], *, place: WritePlace,
                limit_s: float | None = None,
            ) -> list[QueuedTrade]:
                with connect() as conn:
                    OwnedTradeQueue(conn, OWNER).begin_send(
                        key, 0, seen_unanswered_send_count=0, try_round=0, now=NOW,
                    )
                return super().prepare_part(trades, place=place, limit_s=limit_s)

        overtaken = self.stored.save(_OvertakenNotifier("q1"))
        self.worker.work_once()
        self.assertEqual(overtaken.write_attempts, [])
        self.assertEqual(self.parts(key)[0]["unanswered_send_count"], 1)

    def test_part_left_with_three_unanswered_sends_by_a_crash_is_given_up(self) -> None:
        key = self.queue(self.notifier, make_trades(30))
        self.execute(
            "UPDATE trade_queue_parts SET unanswered_send_count = 3, sending_since = ?"
            " WHERE part_number = 0", (NOW - 600,),
        )
        self.work_until_idle(self.worker)
        self.assertEqual(self.notifier.written, [_order_ids(26, 5)])
        self.assertEqual(self.delivery(key)["lost_trade_count"], 25)


class TestDebugInbox(_WorkerTestCase):
    def test_trade_queued_for_the_debug_inbox_is_dropped_once_it_is_off(self) -> None:
        key = self.queue(self.notifier, make_trades(2), has_debug_override=True)
        self.work_until_idle(self.worker)
        self.assertEqual(self.notifier.prepared, [])
        row = self.delivery(key)
        self.assertEqual(
            (row["state"], row["last_error"], row["is_loss_reported"]),
            ("failed", DEBUG_INBOX_OFF_ERROR, 1),
        )
        self.assertEqual(self.emails, [])

    def test_trade_queued_for_the_debug_inbox_is_written_while_it_is_on(self) -> None:
        key = self.queue(self.notifier, make_trades(2), has_debug_override=True)
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "debug/inbox"}):
            self.work_until_idle(self.worker)
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_real_trade_waits_while_the_debug_inbox_is_on(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "debug/inbox"}):
            self.work_until_idle(self.worker)
        self.assertEqual(self.notifier.prepared, [])
        row = self.delivery(key)
        self.assertEqual((row["state"], row["failure_count"]), ("waiting", 0))
        self.clock.advance(NOT_SENDABLE_RETRY_DELAY_S)
        self.work_until_idle(self.worker)
        self.assertEqual(self.delivery(key)["state"], "delivered")


class TestCommitThatFails(_WorkerTestCase):
    def test_progress_is_committed_again_before_anything_else_is_sent(self) -> None:
        key = self.queue(self.notifier, make_trades(50))
        real = OwnedTradeQueue.record_part_written
        failures = [sqlite3.OperationalError("database is locked")] * 3

        def fail_first(
            own: OwnedTradeQueue, key: DeliveryKey, part_number: int, *, now: int,
        ) -> bool:
            if failures:
                # Nothing else was sent while the commit was owed.
                self.assertEqual(len(self.notifier.write_attempts), 1)
                raise failures.pop()
            return real(own, key, part_number, now=now)

        with patch.object(OwnedTradeQueue, "record_part_written", fail_first):
            self.worker.work_once()
        self.assertEqual(failures, [])
        self.assertEqual(self.delivery(key)["written_trade_count"], 25)
        self.work_until_idle(self.worker)
        self.assertEqual(self.notifier.written_order_ids, _order_ids(1, 50))

    def test_answer_is_committed_again_until_it_is_recorded(self) -> None:
        self.notifier.write_errors = [send_failure("refused")]
        key = self.queue(self.notifier, make_trades(2))
        real = OwnedTradeQueue.end_send
        failures = [sqlite3.OperationalError("database is locked")]

        def fail_first(
            own: OwnedTradeQueue, key: DeliveryKey, part_number: int, end: SendEnd,
        ) -> int | None:
            if failures:
                raise failures.pop()
            return real(own, key, part_number, end)

        with patch.object(OwnedTradeQueue, "end_send", fail_first):
            self.worker.work_once()
        self.assertEqual(self.parts(key)[0]["unanswered_send_count"], 0)

    def test_commit_is_repeated_on_a_new_connection_each_time(self) -> None:
        self.queue(self.notifier, make_trades(2))
        used: list[sqlite3.Connection] = []
        real = OwnedTradeQueue.record_part_written

        def fail_twice(
            own: OwnedTradeQueue, key: DeliveryKey, part_number: int, *, now: int,
        ) -> bool:
            used.append(own._conn)
            if len(used) < 3:
                raise sqlite3.OperationalError("disk I/O error")
            return real(own, key, part_number, now=now)

        with patch.object(OwnedTradeQueue, "record_part_written", fail_twice), \
             record_database_work() as work:
            self.worker.work_once()
        self.assertEqual(len({id(conn) for conn in used}), 3)
        self.assertEqual(work.opened_files, ["deliveries.sqlite"] * 3)
        self.assertEqual(self.count_rows("trade_queue_parts"), 0)

    def test_notifier_is_held_back_on_another_connection_than_the_one_that_failed(self) -> None:
        self.queue(self.notifier, make_trades(2))
        with patch.object(
            OwnedTradeQueue, "list_due_deliveries", side_effect=sqlite3.DatabaseError("damaged"),
        ), record_database_work() as work:
            self.worker.work_once()
        self.assertEqual(work.opened_files, ["deliveries.sqlite"] * 2)

    def test_turn_that_fails_unexpectedly_does_not_spin(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        with patch.object(
            OwnedTradeQueue, "list_due_deliveries", side_effect=RuntimeError("ZZ-ERROR-MESSAGE"),
        ):
            self.assertEqual(self.work_until_idle(self.worker), 1)
        self.assertEqual(self.delivery(key)["state"], "waiting")
        self.clock.advance(SERVER_FAILURE_RETRY_DELAY_S)
        self.work_until_idle(self.worker)
        self.assertEqual(self.delivery(key)["state"], "delivered")
        self.assert_nothing_of_a_trade_was_said()


class TestTurns(_WorkerTestCase):
    def test_owner_with_a_huge_backlog_does_not_hold_up_another(self) -> None:
        self.queue(self.notifier, make_trades(2500))
        others = self.stored.save(RecordingQueuedNotifier("q9", owner_id=OTHER_OWNER))
        self.clock.advance(60)
        self.queue(others, make_trades(50))
        for _ in range(4):
            self.worker.work_once()
        self.assertEqual(others.written_order_ids, _order_ids(1, 50))
        self.assertEqual(len(self.notifier.written), 2)

    def test_owner_with_two_notifiers_does_not_get_two_turns_before_another_owner(self) -> None:
        second = self.stored.save(RecordingQueuedNotifier("q2"))
        others = self.stored.save(RecordingQueuedNotifier("q9", owner_id=OTHER_OWNER))
        self.queue(self.notifier, make_trades(100))
        self.queue(second, make_trades(100))
        self.clock.advance(60)
        self.queue(others, make_trades(100))
        for _ in range(2):
            self.worker.work_once()
        self.assertEqual(len(others.written), 1)
        self.assertEqual(len(self.notifier.written) + len(second.written), 1)

    def test_owners_notifiers_take_turns(self) -> None:
        second = self.stored.save(RecordingQueuedNotifier("q2"))
        self.queue(self.notifier, make_trades(250))
        self.clock.advance(60)
        self.queue(second, make_trades(50))
        for _ in range(4):
            self.worker.work_once()
        self.assertEqual(len(second.written), 2)
        self.assertEqual(len(self.notifier.written), 2)

    def test_owner_served_longest_ago_is_next(self) -> None:
        owners = [OwnerId(letter * 32) for letter in "cdef"]
        notifiers = [
            self.stored.save(RecordingQueuedNotifier("q", owner_id=owner_id)) for owner_id in owners
        ]
        for notifier in notifiers:
            self.queue(notifier, make_trades(75))
        for round_number in range(1, 4):
            for _ in owners:
                self.worker.work_once()
            self.assertEqual([len(n.written) for n in notifiers], [round_number] * 4)


class TestWakingOtherThreads(_WorkerTestCase):
    """A thread that is woken reads every due delivery: it is woken when that can find work."""

    def _wakes_during_each_turn(self) -> list[int]:
        wakes: list[int] = []
        with patch.object(self.worker, "wake") as wake:
            while self.worker.work_once():
                wakes.append(wake.call_count)
                wake.reset_mock()
        return wakes

    def test_new_delivery_wakes_one_thread(self) -> None:
        self.worker.wake()
        self.assertEqual([self.worker._wakes.wait(0), self.worker._wakes.wait(0)], [True, False])

    def test_none_when_the_owner_who_has_the_turn_is_the_only_one_due(self) -> None:
        second = self.stored.save(RecordingQueuedNotifier("q2"))
        self.queue(self.notifier, make_trades(30))
        self.queue(second, [make_trade(40)], delivery_id="d2")
        # Two parts of one notifier and one of another, all of one owner.
        self.assertEqual(self._wakes_during_each_turn(), [0, 0, 0])

    def test_one_when_another_owner_is_due_too(self) -> None:
        others = self.stored.save(RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER))
        self.queue(self.notifier, make_trades(30))
        self.queue(others, [make_trade(40)], delivery_id="d2")
        wakes = self._wakes_during_each_turn()
        self.assertEqual(len(wakes), 3)
        # Once the other owner has nothing left, nobody is woken for them.
        self.assertEqual((wakes[0], wakes[-1]), (1, 0))

    def test_none_for_an_owner_whom_another_thread_works_for(self) -> None:
        others = self.stored.save(RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER))
        self.queue(self.notifier, [make_trade(1)])
        self.queue(others, [make_trade(2)], delivery_id="d2")
        self.worker._busy_owner_ids.add(OTHER_OWNER)
        self.assertEqual(self._wakes_during_each_turn(), [0])


class TestThreadWakes(unittest.TestCase):
    def test_wake_that_nobody_waited_for_is_kept_for_one_thread(self) -> None:
        wakes = ThreadWakes(4)
        wakes.wake_one()
        self.assertEqual([wakes.wait(0), wakes.wait(0)], [True, False])

    def test_no_more_wakes_are_kept_than_there_are_threads(self) -> None:
        wakes = ThreadWakes(2)
        for _ in range(10):
            wakes.wake_one()
        self.assertEqual([wakes.wait(0) for _ in range(3)], [True, True, False])

    def test_stop_wakes_every_thread(self) -> None:
        wakes = ThreadWakes(3)
        wakes.wake_all()
        self.assertEqual([wakes.wait(0) for _ in range(4)], [True, True, True, False])

    def test_new_delivery_wakes_one_of_the_threads_that_wait(self) -> None:
        """Each thread that is woken reads every due delivery."""
        wakes = ThreadWakes(3)
        woken = threading.Semaphore(0)

        def wait_then_say() -> None:
            if wakes.wait(10):
                woken.release()

        threads = [threading.Thread(target=wait_then_say, daemon=True) for _ in range(3)]
        for thread in threads:
            thread.start()
        wakes.wake_one()
        self.assertTrue(woken.acquire(timeout=5))
        # Nothing is kept that another thread could take.
        self.assertFalse(wakes.wait(0))
        self.assertEqual(sum(thread.is_alive() for thread in threads), 2)
        wakes.wake_all()
        for thread in threads:
            thread.join(5)
        self.assertFalse(any(thread.is_alive() for thread in threads))


class TestThreads(_WorkerTestCase):
    def test_slow_destination_of_one_owner_does_not_stop_another_owners_writes(self) -> None:
        release = threading.Event()
        is_stuck = threading.Event()

        def wait_for_release(_trades: Sequence[QueuedTrade]) -> None:
            is_stuck.set()
            release.wait(10)

        self.notifier.before_write = wait_for_release
        slow_key = self.queue(self.notifier, make_trades(100))
        others = self.stored.save(RecordingQueuedNotifier("q9", owner_id=OTHER_OWNER))
        others_key = self.queue(others, make_trades(100))
        done = threading.Event()
        others.before_write = lambda trades: done.set() if trades[-1].trade.orderId == "ORD100" else None

        worker = self.make_worker(thread_count=2)
        worker.start()
        try:
            self.assertTrue(is_stuck.wait(5))
            self.assertTrue(done.wait(5))
        finally:
            release.set()
            self.assertTrue(worker.stop(5))
        self.assertEqual(others.written_order_ids, _order_ids(1, 100))
        self.assertEqual(self.delivery(others_key, OTHER_OWNER)["state"], "delivered")
        self.assertLessEqual(int(str(self.delivery(slow_key)["written_trade_count"])), 50)

    def test_never_two_parts_of_one_owner_at_a_time(self) -> None:
        lock = threading.Lock()
        running = {"now": 0, "most": 0}
        second = self.stored.save(RecordingQueuedNotifier("q2"))

        def count_running(_trades: Sequence[QueuedTrade]) -> None:
            with lock:
                running["now"] += 1
                running["most"] = max(running["most"], running["now"])
            threading.Event().wait(0.01)
            with lock:
                running["now"] -= 1

        for notifier in (self.notifier, second):
            notifier.before_write = count_running
            self.queue(notifier, make_trades(150))
        worker = self.make_worker(thread_count=4)
        worker.start()
        try:
            for _ in range(500):
                if len(self.notifier.written) + len(second.written) == 12:
                    break
                threading.Event().wait(0.01)
        finally:
            self.assertTrue(worker.stop(5))
        self.assertEqual(len(self.notifier.written) + len(second.written), 12)
        self.assertEqual(running["most"], 1)

    def test_wake_makes_a_sleeping_worker_look_at_once(self) -> None:
        worker = self.make_worker(thread_count=1, look_interval_s=60)
        worker.start()
        try:
            written = threading.Event()
            self.notifier.before_write = lambda _trades: written.set()
            threading.Event().wait(0.05)
            self.queue(self.notifier, make_trades(2))
            worker.wake()
            self.assertTrue(written.wait(5))
        finally:
            self.assertTrue(worker.stop(5))

    def test_stop_lets_the_write_that_is_going_on_finish_and_begins_no_other(self) -> None:
        release = threading.Event()
        is_writing = threading.Event()

        def wait_for_release(_trades: Sequence[QueuedTrade]) -> None:
            is_writing.set()
            release.wait(10)

        self.notifier.before_write = wait_for_release
        key = self.queue(self.notifier, make_trades(100))
        worker = self.make_worker(thread_count=2)
        worker.start()
        self.assertTrue(is_writing.wait(5))
        self.assertFalse(worker.stop(0.05))
        release.set()
        self.assertTrue(worker.stop(5))
        row = self.delivery(key)
        self.assertEqual((row["state"], row["written_trade_count"]), ("waiting", 25))
        self.assertEqual(len(self.notifier.write_attempts), 1)
        self.assertEqual(self.parts(key)[0]["unanswered_send_count"], 0)

    def test_stop_reaches_a_thread_that_was_looking_when_another_one_woke(self) -> None:
        worker = self.make_worker(thread_count=2, look_interval_s=60)
        first_is_looking = threading.Event()
        other_looked = threading.Event()
        release = threading.Event()
        lock = threading.Lock()

        def look() -> bool:
            with lock:
                is_first = not first_is_looking.is_set()
                first_is_looking.set()
            if is_first:
                release.wait(10)
            else:
                other_looked.set()
            return False

        def count_worker_threads() -> int:
            return sum(
                thread.name in ("trade-queue-0", "trade-queue-1")
                for thread in threading.enumerate()
            )

        # Ends a thread that the stop did not reach, whatever the test found.
        self.addCleanup(worker.wake)
        with patch.object(worker, "work_once", side_effect=look):
            worker.start()
            self.assertTrue(first_is_looking.wait(5))
            self.assertTrue(other_looked.wait(5))
            # The other thread wakes, clears the wake and ends; the first is still looking.
            self.assertFalse(worker.stop(0.2))
            release.set()
            for _ in range(300):
                if count_worker_threads() == 0:
                    break
                threading.Event().wait(0.01)
        self.assertEqual(count_worker_threads(), 0)

    def test_stop_while_the_code_runs_begins_no_write(self) -> None:
        worker = self.make_worker()

        class _StoppedWhilePreparing(RecordingQueuedNotifier):
            def prepare_part(
                self, trades: Sequence[QueuedTrade], *, place: WritePlace,
                limit_s: float | None = None,
            ) -> list[QueuedTrade]:
                worker.stop(0)
                return super().prepare_part(trades, place=place, limit_s=limit_s)

        stopped = self.stored.save(_StoppedWhilePreparing("q1"))
        key = self.queue(stopped, make_trades(2))
        worker.work_once()
        self.assertEqual(stopped.write_attempts, [])
        self.assertEqual(self.parts(key)[0]["unanswered_send_count"], 0)

    def test_worker_starts_once(self) -> None:
        worker = self.make_worker(thread_count=1)
        worker.start()
        try:
            with self.assertRaises(RuntimeError):
                worker.start()
        finally:
            worker.stop(5)


def _over_the_limit(wait_s: float = 40.0) -> PartMustWaitError:
    return PartMustWaitError(wait_s, reached_limit="writes_per_minute")


class TestLimits(_WorkerTestCase):
    def _row_count(self, owner_id: OwnerId = OWNER) -> int:
        with connect() as conn:
            (count,) = conn.execute(
                "SELECT COALESCE(SUM(row_count), 0) FROM trade_queue_row_counts"
                " WHERE owner_id = ?", (owner_id,),
            ).fetchone()
        return int(count)

    def _use_rows(self, row_count: int) -> None:
        with connect() as conn:
            self.assertIsNone(
                OwnedTradeQueue(conn, OWNER).count_rows(row_count, now=int(self.clock())),
            )

    def test_200_deliveries_over_a_limit_cost_one_look_and_no_run_of_the_code(self) -> None:
        for number in range(1, 201):
            self.queue(self.notifier, [make_trade(number)], delivery_id=f"d{number}")
        self.notifier.place_errors = [_over_the_limit()]
        self.assertEqual(self.work_until_idle(self.worker), 1)
        self.assertEqual((self.notifier.place_request_count, self.notifier.prepared), (1, []))
        self.clock.advance(39)
        self.assertFalse(self.worker.work_once())
        self.clock.advance(1)
        self.work_until_idle(self.worker)
        self.assertEqual(self.notifier.written_order_ids, _order_ids(1, 200))

    def test_rows_of_the_hour_stop_the_code_from_being_run(self) -> None:
        self._use_rows(MAX_ROWS_PER_HOUR - 30)
        key = self.queue(self.notifier, make_trades(60))
        self.work_until_idle(self.worker)
        # In the middle of a delivery: what was written is remembered.
        self.assertEqual(self.notifier.prepared, [_order_ids(1, 25)])
        self.assertEqual(self.delivery(key)["written_trade_count"], 25)
        with connect() as conn:
            wait = OwnedTradeQueue(conn, OWNER).find_limit_wait("q1", now=int(self.clock()))
        if wait is None:
            raise AssertionError("no limit is waited for")
        self.assertEqual((wait.limit, wait.until), ("rows_per_hour", NOW + 61 * 60))
        self.clock.now = wait.until
        self.work_until_idle(self.worker)
        self.assertEqual(self.notifier.written_order_ids, _order_ids(1, 60))
        self.assertEqual(self.delivery(key)["state"], "delivered")

    def test_wait_for_a_limit_is_no_failure(self) -> None:
        self.notifier.place_errors = [_over_the_limit(60)] * 30
        key = self.queue(self.notifier, make_trades(2))
        upkeep = self.make_upkeep(self.worker.turn_log)
        for _ in range(30):
            self.work_until_idle(self.worker)
            upkeep.run_once()
            self.clock.advance(60)
        # Not even the host's email about a queue that is late.
        self.assertEqual((self.emails, upkeep.find_late_waits_s()), ([], []))
        row = self.delivery(key)
        self.assertEqual((row["failure_count"], row["last_error"]), (0, None))
        with connect() as conn:
            queue = OwnedTradeQueue(conn, OWNER)
            state = queue.get_notifier_state("q1")
            self.assertIsNone(queue.find_last_problem("q1"))
        self.assertEqual(
            (state.first_failure_at, state.last_failure_at, state.hold_failure_count),
            (None, None, 0),
        )

    def test_trades_that_expire_meanwhile_are_reported_as_ever(self) -> None:
        notifier = self.stored.save(RecordingQueuedNotifier("q1", keep_unsent_days=1))
        notifier.place_errors = [_over_the_limit(2 * DAY_S)]
        key = self.queue(notifier, make_trades(2))
        self.worker.work_once()
        self.clock.advance(DAY_S)
        self.make_upkeep().run_once()
        self.assertEqual(self.delivery(key)["state"], "failed")
        self.assertEqual(len(self.emails), 1)

    def test_only_what_may_be_written_counts_as_rows(self) -> None:
        cases: list[tuple[Exception | None, int]] = [
            (None, 2), (send_failure("no_answer", "destination"), 2),
            (send_failure("refused"), 0), (send_failure("not_sent"), 0),
            (_over_the_limit(), 0), (RuntimeError("bug"), 2),
        ]
        for number, (error, expected) in enumerate(cases):
            with self.subTest(error=error):
                notifier = self.stored.save(RecordingQueuedNotifier(f"n{number}"))
                notifier.write_errors = [] if error is None else [error]
                before = self._row_count()
                self.queue(notifier, make_trades(2))
                self.worker.work_once()
                self.assertEqual(self._row_count() - before, expected)

    def test_rows_are_given_back_when_nothing_is_sent(self) -> None:
        for error in (send_failure("not_sent", "code"), PartMustWaitError(5), RuntimeError("bug")):
            self.notifier.prepare_errors.append(error)
        self.queue(self.notifier, make_trades(2))
        for _ in range(3):
            self.worker.work_once()
            self.assertEqual(self._row_count(), 0)
            self.clock.advance(DAY_S // 4)

    def test_error_after_the_write_leaves_the_rows_counted(self) -> None:
        cases: list[tuple[Exception | None, str]] = [
            (None, "record_notifier_success"),
            (send_failure("no_answer", "destination"), "record_failure"),
        ]
        for number, (error, failing_record) in enumerate(cases):
            with self.subTest(failing_record):
                notifier = self.stored.save(RecordingQueuedNotifier(f"n{number}"))
                notifier.write_errors = [] if error is None else [error]
                before = self._row_count()
                self.queue(notifier, make_trades(2))
                with patch.object(
                    OwnedTradeQueue, failing_record,
                    side_effect=sqlite3.OperationalError("database is locked"),
                ):
                    self.worker.work_once()
                self.assertEqual(len(notifier.write_attempts), 1)
                self.assertEqual(self._row_count() - before, 2)

    def test_second_try_takes_another_place_and_the_same_rows(self) -> None:
        self.notifier.write_errors = [QueuedSendError(
            "x", reason="HTTP 401", outcome="refused", cause="destination", can_retry_now=True,
        )]
        self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        self.assertEqual(self.notifier.written, [_order_ids(1, 2)])
        self.assertEqual((self.notifier.place_request_count, self._row_count()), (2, 2))

    def test_destination_that_refuses_for_a_limit_holds_the_notifier_and_loses_nothing(
        self,
    ) -> None:
        self.notifier.write_errors = [_over_the_limit(60)] * 5
        key = self.queue(self.notifier, make_trades(2))
        for _ in range(5):
            self.work_until_idle(self.worker)
            # Five refusals in a row: none counts as a send without an answer.
            self.assertEqual(self.parts(key)[0]["unanswered_send_count"], 0)
            self.assertEqual((self.emails, self.delivery(key)["failure_count"]), ([], 0))
            self.assertEqual(self.notifier.held_part_count, 0)
            self.clock.advance(60)
        self.work_until_idle(self.worker)
        self.assertEqual(self.notifier.written, [_order_ids(1, 2)])

    def test_debug_inbox_gets_rows_without_a_count(self) -> None:
        self.notifier.are_rows_counted = False
        self._use_rows(MAX_ROWS_PER_HOUR)
        self.queue(self.notifier, make_trades(30))
        self.work_until_idle(self.worker)
        self.assertEqual(len(self.notifier.written_order_ids), 30)
        self.assertEqual(self._row_count(), MAX_ROWS_PER_HOUR)

    def test_replay_counts_as_rows(self) -> None:
        self.queue(self.notifier, make_trades(2))
        self.queue(self.notifier, make_trades(2), replay_id="again")
        self.work_until_idle(self.worker)
        self.assertEqual(self._row_count(), 4)

    def test_restart_keeps_the_rows_of_the_hour(self) -> None:
        self._use_rows(MAX_ROWS_PER_HOUR)
        self.queue(self.notifier, make_trades(1))
        self.make_worker().work_once()
        self.assertEqual(self.notifier.prepared, [])

    def test_owner_over_a_limit_does_not_hold_up_another(self) -> None:
        others = self.stored.save(RecordingQueuedNotifier("q9", owner_id=OTHER_OWNER))
        self._use_rows(MAX_ROWS_PER_HOUR)
        self.queue(self.notifier, make_trades(30))
        self.queue(others, make_trades(30))
        self.work_until_idle(self.worker)
        self.assertEqual((self.notifier.written, len(others.written_order_ids)), ([], 30))

    def test_two_notifiers_of_an_owner_share_the_hour(self) -> None:
        second = self.stored.save(RecordingQueuedNotifier("q2"))
        self._use_rows(MAX_ROWS_PER_HOUR - 25)
        self.queue(self.notifier, make_trades(25))
        self.queue(second, make_trades(25))
        self.work_until_idle(self.worker)
        self.assertEqual(len(self.notifier.written) + len(second.written), 1)

    def test_save_has_the_limit_looked_at_again_and_does_not_pass_it(self) -> None:
        self._use_rows(MAX_ROWS_PER_HOUR)
        self.queue(self.notifier, make_trades(1))
        self.work_until_idle(self.worker)
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).try_at_once("q1", now=int(self.clock()))
        self.assertTrue(self.worker.work_once())
        self.assertFalse(self.worker.work_once())
        self.assertEqual(self.notifier.prepared, [])

    def test_threads_look_again_when_the_wait_ends_not_later(self) -> None:
        worker = self.make_worker(look_interval_s=30)
        self.assertEqual(worker._time_to_next_look_s(), 30)
        self.notifier.place_errors = [_over_the_limit(8)]
        self.queue(self.notifier, make_trades(1))
        worker.work_once()
        self.assertEqual(worker._time_to_next_look_s(), 8)
        self.clock.advance(7.5)
        self.assertEqual(worker._time_to_next_look_s(), 0.5)

    def test_wait_that_cannot_be_read_leaves_the_usual_time_between_looks(self) -> None:
        worker = self.make_worker(look_interval_s=30)
        self.notifier.place_errors = [_over_the_limit(8)]
        self.queue(self.notifier, make_trades(1))
        worker.work_once()
        with patch(
            "relay_core.deliveries.trade_queue.worker.find_next_wait_end_of_all_owners",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.assertEqual(worker._time_to_next_look_s(), 30)
        self.assertEqual(
            [line for line in self.log_lines if "the next wait" in line],
            [
                "ERROR deliveries.trade_queue Trade queue: the next wait cannot be read "
                "(OperationalError)",
            ],
        )

    def test_rows_that_cannot_be_counted_are_not_written(self) -> None:
        self.queue(self.notifier, make_trades(1))
        with patch.object(
            OwnedTradeQueue, "count_rows", side_effect=sqlite3.OperationalError("disk is full"),
        ):
            self.worker.work_once()
        self.assertEqual((self.notifier.prepared, self.notifier.write_attempts), ([], []))

    def test_rows_that_cannot_be_given_back_change_nothing_else(self) -> None:
        """The failure is recorded and the wait is kept: the rows only stay counted."""
        self.notifier.write_errors = [send_failure("refused"), _over_the_limit(40)]
        key = self.queue(self.notifier, make_trades(2))
        with patch.object(
            OwnedTradeQueue, "give_back_rows",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.worker.work_once()
            row = self.delivery(key)
            self.assertEqual((row["failure_count"], row["last_error"]), (1, "HTTP 503"))
            self.clock.advance(60)
            self.worker.work_once()
        with connect() as conn:
            wait = OwnedTradeQueue(conn, OWNER).find_limit_wait("q1", now=int(self.clock()))
        if wait is None:
            raise AssertionError("no limit is waited for")
        self.assertEqual((wait.limit, wait.until), ("writes_per_minute", NOW + 100))
        self.assertEqual((self.delivery(key)["failure_count"], self._row_count()), (1, 4))
        self.assertEqual(
            sum("stay counted for an hour (OperationalError)" in line for line in self.log_lines),
            2,
        )


class TestWhatCountsTowardsAPause(_WorkerTestCase):
    def _failing_since(self, notifier_id: str = "q1") -> int | None:
        with connect() as conn:
            return OwnedTradeQueue(conn, OWNER).get_notifier_state(notifier_id).failing_since

    def _work_once_with(
        self, notifier: RecordingQueuedNotifier, *, has_debug_override: bool = False,
    ) -> None:
        self.stored.save(notifier)
        self.queue(
            notifier, make_trades(2), delivery_id=notifier.instance_label,
            has_debug_override=has_debug_override,
        )
        self.assertTrue(self.worker.work_once())

    def test_what_the_notifier_says_counts_whatever_step_failed(self) -> None:
        for number, counts in enumerate((True, False)):
            for cause in ("trade", "code", "destination"):
                for step in ("place", "prepare", "write"):
                    notifier = RecordingQueuedNotifier(f"n-{number}-{cause}-{step}")
                    error = send_failure("refused", cause, counts_towards_pause=counts)
                    {"place": notifier.place_errors, "prepare": notifier.prepare_errors,
                     "write": notifier.write_errors}[step].append(error)
                    with self.subTest(cause=cause, step=step, counts=counts):
                        self._work_once_with(notifier)
                        self.assertEqual(
                            self._failing_since(notifier.instance_label), NOW if counts else None,
                        )

    def test_failure_of_an_attempt_during_which_a_try_was_requested_is_recorded(self) -> None:
        """Requests that are repeated while the code runs must not keep it from ever counting."""

        class _AsksForATryWhileItsCodeRuns(RecordingQueuedNotifier):
            def prepare_part(
                self, trades: Sequence[QueuedTrade], *, place: WritePlace,
                limit_s: float | None = None,
            ) -> list[QueuedTrade]:
                try_waiting_trades_on_request(OWNER, self.instance_label)
                raise send_failure("not_sent", "code", counts_towards_pause=True)

        self._work_once_with(_AsksForATryWhileItsCodeRuns("q1"))
        with connect() as conn:
            state = OwnedTradeQueue(conn, OWNER).get_notifier_state("q1")
        self.assertEqual(
            (state.failing_since, state.last_counted_failure_at, state.hold_cause),
            (NOW, NOW, "code"),
        )
        self.assertEqual(state.held_until, NOW + 60)

    def test_a_limit_a_turn_and_a_server_failure_do_not(self) -> None:
        errors: list[Exception] = [
            PartMustWaitError(5, reached_limit="writes_per_minute"), PartMustWaitError(5),
            send_failure("not_sent", "server", counts_towards_pause=True), RuntimeError("a bug"),
        ]
        for number, error in enumerate(errors):
            with self.subTest(type(error).__name__):
                self._work_once_with(RecordingQueuedNotifier(f"n{number}", prepare_errors=[error]))
                self.assertIsNone(self._failing_since(f"n{number}"))

    def test_error_after_the_write_began_does_but_not_for_the_debug_inbox(self) -> None:
        self._work_once_with(RecordingQueuedNotifier("n1", write_errors=[RuntimeError("a bug")]))
        self.assertEqual(self._failing_since("n1"), NOW)
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "local-dev"}):
            self._work_once_with(
                RecordingQueuedNotifier("n2", write_errors=[RuntimeError("a bug")]),
                has_debug_override=True,
            )
        self.assertIsNone(self._failing_since("n2"))

    def test_what_the_notifier_says_does_not_count_for_the_debug_inbox(self) -> None:
        for step in ("place", "prepare", "write"):
            notifier = RecordingQueuedNotifier(f"n-{step}")
            {"place": notifier.place_errors, "prepare": notifier.prepare_errors,
             "write": notifier.write_errors}[step].append(
                send_failure("refused", "code", counts_towards_pause=True),
            )
            with self.subTest(step=step), patch.dict(
                os.environ, {"DEBUG_WEBHOOK_PATH": "local-dev"},
            ):
                self._work_once_with(notifier, has_debug_override=True)
                self.assertEqual(notifier.place_request_count, 1)
                self.assertIsNone(self._failing_since(notifier.instance_label))

    def test_last_send_of_a_part_that_is_given_up_does_not_for_the_debug_inbox(self) -> None:
        self.notifier.write_errors = [
            send_failure("no_answer", "destination", counts_towards_pause=True)
            for _ in range(MAX_UNANSWERED_SENDS)
        ]
        key = self.queue(self.notifier, make_trades(2), has_debug_override=True)
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "local-dev"}):
            for _ in range(MAX_UNANSWERED_SENDS):
                self.worker.work_once()
                self.clock.advance(DAY_S / 4)
        self.assertEqual(self.delivery(key)["state"], "failed")
        with connect() as conn:
            state = OwnedTradeQueue(conn, OWNER).get_notifier_state("q1")
        self.assertEqual((state.failing_since, state.last_counted_failure_at), (None, None))

    def test_last_send_of_a_part_that_is_given_up_does(self) -> None:
        self.notifier.write_errors = [
            send_failure("no_answer", "destination", counts_towards_pause=True)
            for _ in range(MAX_UNANSWERED_SENDS)
        ]
        self.queue(self.notifier, make_trades(2))
        for _ in range(MAX_UNANSWERED_SENDS):
            self.worker.work_once()
            self.clock.advance(DAY_S / 4)
        with connect() as conn:
            state = OwnedTradeQueue(conn, OWNER).get_notifier_state("q1")
        self.assertEqual(
            (state.failing_since, state.last_counted_failure_at), (NOW, NOW + DAY_S // 2),
        )

    def test_a_written_part_ends_it(self) -> None:
        self.notifier.prepare_errors = [
            send_failure("not_sent", "destination", counts_towards_pause=True),
        ]
        self.queue(self.notifier, make_trades(2))
        self.worker.work_once()
        self.assertEqual(self._failing_since(), NOW)
        self.clock.advance(60)
        self.worker.work_once()
        self.assertIsNone(self._failing_since())

    def test_first_failure_email_says_after_how_many_days_it_is_paused(self) -> None:
        notifier = RecordingQueuedNotifier(
            "n1", keep_unsent_days=30, prepare_errors=[send_failure("not_sent", "destination")],
        )
        self._work_once_with(notifier)
        self.assertIn("written for 30 days, RelayPort pauses the notifier.", self.emails[0][1])
