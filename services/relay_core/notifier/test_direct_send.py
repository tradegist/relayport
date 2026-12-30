"""Unit tests for a direct send: its parts, its time, and what a lost answer leads to."""

import sqlite3
from collections.abc import Sequence
from unittest.mock import patch

from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.limits import MAX_UNANSWERED_SENDS
from relay_core.deliveries.trade_queue.queueing import TradesNotQueuedError
from relay_core.deliveries.trade_queue.store import NO_ANSWER_ERROR, OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    OWNER,
    QueueTestCase,
    RecordingQueuedNotifier,
    make_payload,
    make_trade,
    make_trades,
    send_failure,
)
from relay_core.notifier import NotificationError
from relay_core.notifier.queued_notifier import (
    MIN_DIRECT_WRITE_S,
    PartMustWaitError,
    QueuedSendError,
    QueuedTrade,
)
from relay_core.notifier.test_trade_queue_dispatch import _DispatchTestCase
from shared import Trade


def _retry_now_failure() -> QueuedSendError:
    return QueuedSendError(
        "token ended", reason="HTTP 401", outcome="refused", cause="destination",
        can_retry_now=True,
    )


class _DirectSendTestCase(_DispatchTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.notifier = RecordingQueuedNotifier("q0", keep_unsent_days=0)

    def send(self, trades: Sequence[Trade]) -> bool:
        """What an engine does with *trades*. True when it marks them."""
        try:
            self._notify([self.notifier], make_payload(*trades))
        except (NotificationError, TradesNotQueuedError):
            return False
        return True

    def counts(self) -> list[int]:
        with connect() as conn:
            return [row[0] for row in conn.execute(
                "SELECT unanswered_send_count FROM trade_queue_direct_sends ORDER BY rowid",
            )]

    def given_up_rows(self) -> list[tuple[object, ...]]:
        with connect() as conn:
            return [tuple(row) for row in conn.execute(
                "SELECT state, trade_count, lost_trade_count, last_error, is_loss_reported"
                " FROM deliveries WHERE replay_id LIKE 'given-up-%' ORDER BY rowid",
            )]

    def delivered_count(self) -> int:
        with connect() as conn:
            [count] = conn.execute(
                "SELECT COUNT(*) FROM deliveries WHERE state = 'delivered'",
            ).fetchone()
        return int(count)


class TestParts(_DirectSendTestCase):
    def test_more_than_25_trades_are_sent_in_parts(self) -> None:
        self.assertTrue(self.send(make_trades(60)))
        self.assertEqual([len(part) for part in self.notifier.sent_directly], [25, 25, 10])
        self.assertEqual(self.notifier.held_part_count, 0)
        self.assertEqual(self.counts(), [])

    def test_stop_halfway_goes_on_where_it_stopped(self) -> None:
        trades = make_trades(60)

        def fail_the_second(part: list[QueuedTrade]) -> None:
            if part[0].trade.orderId == "ORD26":
                raise send_failure("refused", "destination")

        self.notifier.before_write = fail_the_second
        self.assertFalse(self.send(trades))
        # The third part would fail in the same way.
        self.assertEqual([part[0] for part in self.notifier.sent_directly], ["ORD1"])
        self.notifier.before_write = None
        # The other engine may send them with newer ones, under another id.
        self.assertTrue(self.send([*trades, make_trade(61)]))
        self.assertEqual(
            [order_id for part in self.notifier.sent_directly for order_id in part],
            [trade.orderId for trade in make_trades(61)],
        )

    def test_failure_of_one_part_alone_lets_the_next_go_on(self) -> None:
        self.notifier.direct_errors = [send_failure("refused", "trade")]
        self.assertFalse(self.send(make_trades(30)))
        self.assertEqual([part[0] for part in self.notifier.sent_directly], ["ORD26"])

    def test_part_is_released_whatever_happens(self) -> None:
        for error in (send_failure("refused"), send_failure("no_answer"), RuntimeError("bug")):
            self.notifier.direct_errors = [error]
            self.send(make_trades(2))
            self.assertEqual(self.notifier.held_part_count, 0)


class TestRetryAtOnce(_DirectSendTestCase):
    def test_once(self) -> None:
        self.notifier.direct_errors = [_retry_now_failure()]
        self.assertTrue(self.send(make_trades(2)))
        self.assertEqual((len(self.notifier.sent_directly), self.counts()), (1, []))
        self.notifier.direct_errors = [_retry_now_failure(), _retry_now_failure()]
        self.assertFalse(self.send([make_trade(3)]))

    def test_every_write_is_counted_before_it_leaves(self) -> None:
        seen: list[list[int]] = []
        self.notifier.before_write = lambda _part: seen.append(self.counts())
        self.notifier.direct_errors = [_retry_now_failure()]
        self.send([make_trade(1)])
        # The refusal of the first is an answer, so the second counts from one.
        self.assertEqual(seen, [[1], [1]])


class TestTime(_DirectSendTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = 1000.0
        patcher = patch(
            "relay_core.notifier.direct_send.time.monotonic", side_effect=lambda: self.now,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_write_begins_with_less_than_five_seconds_left(self) -> None:
        prepare = self.notifier.prepare_part

        def prepare_slowly(
            trades: Sequence[QueuedTrade], *, limit_s: float | None = None,
        ) -> list[QueuedTrade]:
            self.now += 15 - MIN_DIRECT_WRITE_S + 0.1
            return prepare(trades, limit_s=limit_s)

        with patch.object(self.notifier, "prepare_part", prepare_slowly):
            self.assertFalse(self.send(make_trades(2)))
        self.assertEqual((self.notifier.sent_directly, self.counts()), ([], []))
        self.assertEqual(self.notifier.held_part_count, 0)
        self.assertEqual(self._rows()["q0"]["last_error"], "Out of time")

    def test_time_runs_out_between_two_parts(self) -> None:
        def write_slowly(_part: list[QueuedTrade]) -> None:
            self.now += 11

        self.notifier.before_write = write_slowly
        self.assertFalse(self.send(make_trades(30)))
        self.assertEqual([part[0] for part in self.notifier.sent_directly], ["ORD1"])
        self.assertTrue(self.send(make_trades(30)))
        self.assertEqual([part[0] for part in self.notifier.sent_directly], ["ORD1", "ORD26"])

    def test_turn_that_does_not_come_is_not_a_send(self) -> None:
        self.notifier.prepare_errors = [PartMustWaitError(5)]
        self.assertFalse(self.send(make_trades(2)))
        self.assertEqual((self.counts(), self._rows()["q0"]["last_error"]), (
            [], "No turn came in time",
        ))


class TestLostAnswers(_DirectSendTestCase):
    def test_given_up_after_three_and_the_fills_are_marked(self) -> None:
        self.notifier.direct_errors = [send_failure("no_answer", "destination")] * 5
        trades = make_trades(2)
        self.assertFalse(self.send(trades))
        self.assertEqual(self.counts(), [1, 1])
        self.assertFalse(self.send(trades))
        self.assertTrue(self.send(trades))
        self.assertEqual(self.given_up_rows(), [("failed", 2, 2, NO_ANSWER_ERROR, 0)])
        self.assertEqual(self.delivered_count(), 0)
        # Never sent again, under any id.
        self.assertTrue(self.send(trades))
        self.assertTrue(self.send([*trades]))
        self.assertEqual(len(self.notifier.direct_errors), 5 - MAX_UNANSWERED_SENDS)
        self.assertEqual(len(self.given_up_rows()), 1)

    def test_owner_is_emailed_about_what_was_given_up(self) -> None:
        self.notifier.direct_errors = [send_failure("no_answer", "destination")] * 3
        self.stored.save(self.notifier)
        for _ in range(3):
            self.send(make_trades(2))
        self.send_alert.reset_mock()
        self.make_upkeep().run_once()
        [(subject, body)] = self.emails
        self.assertIn("Notifier q0", subject)
        self.assertIn("2", body)
        self.assert_nothing_of_a_trade_was_said()

    def test_counted_for_each_trade_whatever_it_is_sent_with(self) -> None:
        """A poll sends the same trade with a newer one each time."""
        self.notifier.direct_errors = [send_failure("no_answer", "destination")] * 3
        self.send([make_trade(1)])
        self.send([make_trade(1), make_trade(2)])
        self.assertFalse(self.send([make_trade(1), make_trade(2), make_trade(3)]))
        self.assertEqual([row[2] for row in self.given_up_rows()], [1])
        self.assertTrue(self.send([make_trade(1), make_trade(2), make_trade(3)]))
        self.assertEqual(self.notifier.sent_directly, [["ORD2", "ORD3"]])

    def test_payload_with_a_trade_that_was_given_up_is_not_recorded_as_delivered(self) -> None:
        self.notifier.direct_errors = [send_failure("no_answer")]
        self.send([make_trade(1)])
        self.execute("UPDATE trade_queue_direct_sends SET unanswered_send_count = 3")
        self.assertTrue(self.send([make_trade(1), make_trade(2)]))
        self.assertEqual(self.notifier.sent_directly, [["ORD2"]])
        self.assertEqual(self.delivered_count(), 0)

    def test_unexpected_error_of_the_write_counts_as_no_answer(self) -> None:
        """Nothing says that the request did not leave."""
        self.notifier.direct_errors = [RuntimeError("bug")] * 5
        for _ in range(3):
            self.send([make_trade(1)])
        self.assertTrue(self.send([make_trade(1)]))
        self.assertEqual(len(self.notifier.direct_errors), 5 - MAX_UNANSWERED_SENDS)
        self.assertEqual(len(self.given_up_rows()), 1)

    def test_an_answer_starts_the_count_again(self) -> None:
        self.notifier.direct_errors = [
            send_failure("no_answer"), send_failure("no_answer"), send_failure("refused"),
            send_failure("no_answer"), send_failure("no_answer"),
        ]
        for _ in range(5):
            self.assertFalse(self.send([make_trade(1)]))
        self.assertTrue(self.send([make_trade(1)]))
        self.assertEqual((self.given_up_rows(), self.counts()), ([], []))

    def test_send_that_never_left_is_not_counted(self) -> None:
        self.notifier.direct_errors = [send_failure("not_sent", "destination")] * 5
        for _ in range(5):
            self.assertFalse(self.send([make_trade(1)]))
        self.assertEqual(self.counts(), [0])
        self.assertTrue(self.send([make_trade(1)]))

    def test_relay_killed_during_the_third_send_gives_up_at_the_next(self) -> None:
        """The count says three, and nothing recorded how the last send ended."""
        self.notifier.direct_errors = [send_failure("no_answer")]
        self.send([make_trade(1)])
        self.execute("UPDATE trade_queue_direct_sends SET unanswered_send_count = 3")
        self.assertTrue(self.send([make_trade(1)]))
        self.assertEqual(self.notifier.sent_directly, [])
        self.assertEqual(len(self.given_up_rows()), 1)

    def test_nothing_is_sent_when_it_cannot_be_counted(self) -> None:
        with patch.object(
            OwnedTradeQueue, "begin_direct_send", side_effect=sqlite3.OperationalError("locked"),
        ):
            self.assertFalse(self.send([make_trade(1)]))
        self.assertEqual((self.notifier.sent_directly, self.notifier.held_part_count), ([], 0))

    def test_replay_is_not_counted(self) -> None:
        self.notifier.direct_errors = [send_failure("no_answer")] * 4
        for _ in range(4):
            with self.assertRaises(NotificationError):
                self._notify(
                    [self.notifier], make_payload(make_trade(1)), send_kind="replay",
                    record_deliveries=False,
                )
        self.assertEqual((self.counts(), self.given_up_rows()), ([], []))

    def test_counts_belong_to_one_owner(self) -> None:
        self.notifier.direct_errors = [send_failure("no_answer")]
        self.send([make_trade(1)])
        with connect() as conn:
            owners = conn.execute("SELECT owner_id FROM trade_queue_direct_sends").fetchall()
        self.assertEqual(owners, [(OWNER,)])


class TestWhoIsTold(_DirectSendTestCase):
    def test_nobody_when_the_notifier_already_emailed_whoever_can_fix_it(self) -> None:
        for is_reported, email_count in ((True, 0), (False, 1)):
            self.send_alert.reset_mock()
            self.notifier.direct_errors = [QueuedSendError(
                "x", reason="Google: HTTP 401", outcome="not_sent", cause="deployment",
                is_reported=is_reported,
            )]
            self.assertFalse(self.send([make_trade(1)]))
            self.assertEqual(self.send_alert.call_count, email_count)


# The tests of the imported base classes run in their own modules.
del _DispatchTestCase, QueueTestCase
