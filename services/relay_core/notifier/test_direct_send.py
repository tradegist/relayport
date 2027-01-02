"""Unit tests for a direct send: its parts, its time, and what a lost answer leads to."""

import os
import sqlite3
from collections.abc import Sequence
from unittest.mock import patch

from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.code_error import CodeErrorDetail
from relay_core.deliveries.trade_queue.limits import MAX_ROWS_PER_HOUR, MAX_UNANSWERED_SENDS
from relay_core.deliveries.trade_queue.queueing import TradesNotQueuedError
from relay_core.deliveries.trade_queue.store import NO_ANSWER_ERROR, OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    OTHER_OWNER,
    OTHER_RELAY,
    OWNER,
    RecordingQueuedNotifier,
    make_payload,
    make_trade,
    make_trades,
    send_failure,
)
from relay_core.notifier import NotificationError, notify
from relay_core.notifier.queued_notifier import (
    MIN_DIRECT_WRITE_S,
    OUT_OF_TIME_REASON,
    PartMustWaitError,
    QueuedSendError,
    QueuedTrade,
    WritePlace,
)
from relay_core.notifier.test_trade_queue_dispatch import _DispatchTestCase, _Webhook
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
            trades: Sequence[QueuedTrade], *, place: WritePlace, limit_s: float | None = None,
        ) -> list[QueuedTrade]:
            self.now += 15 - MIN_DIRECT_WRITE_S + 0.1
            return prepare(trades, place=place, limit_s=limit_s)

        with patch.object(self.notifier, "prepare_part", prepare_slowly):
            self.assertFalse(self.send(make_trades(2)))
        self.assertEqual((self.notifier.sent_directly, self.counts()), ([], []))
        self.assertEqual(self.notifier.held_part_count, 0)
        self.assertEqual(self._rows()["q0"]["last_error"], OUT_OF_TIME_REASON)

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
            [], "The file was busy with other writes, so the trades were not written.",
        ))

    def test_turn_of_the_code_that_does_not_come_says_so(self) -> None:
        self.notifier.prepare_errors = [PartMustWaitError(5, waits_for_code_turn=True)]
        self.assertFalse(self.send(make_trades(2)))
        self.assertEqual((self.counts(), self._rows()["q0"]["last_error"]), (
            [], "RelayPort was too busy to run the code in time, so the trades were not written.",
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
                "x", reason="Google: HTTP 401", outcome="not_sent", cause="server",
                is_reported=is_reported,
            )]
            self.assertFalse(self.send([make_trade(1)]))
            self.assertEqual(self.send_alert.call_count, email_count)

    def test_host_is_not_emailed_about_the_notifier_of_another_user(self) -> None:
        notifier = RecordingQueuedNotifier("q0", owner_id=OTHER_OWNER, keep_unsent_days=0)
        notifier.direct_errors = [send_failure()]
        with self.assertRaises(NotificationError):
            notify(
                [notifier], make_payload(make_trade(1), relay_id=OTHER_RELAY), retry_delay_ms=0,
                relay_id=OTHER_RELAY, owner_id=OTHER_OWNER, record_deliveries=True,
            )
        self.send_alert.assert_not_called()
        self.assertTrue(any("only the admin has an address" in line for line in self.log_lines))

    def test_nor_when_a_limit_stopped_it_next_to_a_notifier_that_succeeded(self) -> None:
        """Nobody sends these trades again, so they are lost for it: its owner is told."""
        webhook = _Webhook("w-other")
        webhook.owner_id = OTHER_OWNER
        notifier = RecordingQueuedNotifier("q0", owner_id=OTHER_OWNER, keep_unsent_days=0)
        notifier.place_errors = [PartMustWaitError(40, reached_limit="writes_per_minute")]
        notify(
            [webhook, notifier], make_payload(make_trade(1), relay_id=OTHER_RELAY),
            retry_delay_ms=0, relay_id=OTHER_RELAY, owner_id=OTHER_OWNER,
            record_deliveries=True,
        )
        self.send_alert.assert_not_called()
        self.assertTrue(any("only the admin has an address" in line for line in self.log_lines))


# The tests of the imported base class run in its own module.
del _DispatchTestCase


class TestLimits(_DirectSendTestCase):
    """A limit stops a direct send, which does not wait for it."""

    def _over_the_limit(self) -> PartMustWaitError:
        return PartMustWaitError(40, reached_limit="writes_per_minute")

    def _row_count(self) -> int:
        with connect() as conn:
            [count] = conn.execute(
                "SELECT COALESCE(SUM(row_count), 0) FROM trade_queue_row_counts",
            ).fetchone()
        return int(count)

    def _let_an_hour_pass(self) -> None:
        self.execute("UPDATE trade_queue_row_counts SET counted_minute = counted_minute - 61")

    def _use_rows(self, row_count: int) -> None:
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).count_rows(row_count, now=int(self.clock()))

    def test_alone_the_engine_sends_them_again_and_nobody_is_told(self) -> None:
        self.notifier.place_errors = [self._over_the_limit()]
        self.assertFalse(self.send(make_trades(2)))
        self.assertEqual((self.notifier.direct_limits_s, self.counts()), ([], []))
        # No "Failing" in the list either: what a limit stops did not fail.
        self.assertEqual((self._rows(), self.emails), ({}, []))
        self.assertTrue(self.send(make_trades(2)))
        self.assertEqual(len(self.notifier.sent_directly), 1)

    def test_in_the_middle_what_was_written_is_not_written_again(self) -> None:
        self._use_rows(MAX_ROWS_PER_HOUR - 30)
        self.assertFalse(self.send(make_trades(60)))
        self.assertEqual([part[0] for part in self.notifier.sent_directly], ["ORD1"])
        self._let_an_hour_pass()
        self.assertTrue(self.send(make_trades(60)))
        self.assertEqual(
            [order_id for part in self.notifier.sent_directly for order_id in part],
            [trade.orderId for trade in make_trades(60)],
        )
        self.assertEqual(self.emails, [])

    def test_first_poll_with_more_trades_than_an_hour_allows(self) -> None:
        trades = make_trades(MAX_ROWS_PER_HOUR + 40)
        self.assertFalse(self.send(trades))
        self.assertEqual(
            sum(len(part) for part in self.notifier.sent_directly), MAX_ROWS_PER_HOUR,
        )
        # Each poll until then writes none and runs no code.
        runs = len(self.notifier.direct_limits_s)
        self.assertFalse(self.send(trades))
        self.assertEqual(len(self.notifier.direct_limits_s), runs)
        self._let_an_hour_pass()
        self.assertTrue(self.send(trades))
        written = [order_id for part in self.notifier.sent_directly for order_id in part]
        self.assertEqual(written, [trade.orderId for trade in trades])
        self.assertEqual(self.emails, [])

    def test_next_to_a_webhook_that_got_them_they_are_lost_and_the_owner_is_told(self) -> None:
        self.notifier.place_errors = [self._over_the_limit()]
        self._notify([_Webhook("w1"), self.notifier], make_payload(*make_trades(2)))
        row = self._rows()["q0"]
        self.assertEqual(
            (row["state"], row["is_resent_by_engine"], row["last_error"]),
            ("failed", 0, "Too many rows were sent, so the trades were not written."),
        )
        [(subject, _body)] = self.emails
        self.assertTrue(subject.endswith("so the trades were not written"), subject)

    def test_next_to_a_webhook_that_failed_too_only_that_one_is_recorded(self) -> None:
        self.notifier.place_errors = [self._over_the_limit()]
        webhook = _Webhook("w1", errors=[send_failure()] * 3)
        with self.assertRaises(NotificationError):
            self._notify([webhook, self.notifier], make_payload(*make_trades(2)))
        self.assertEqual(self._states(), {"w1": "failed"})

    def test_full_queue_stops_in_the_same_way(self) -> None:
        self.notifier = RecordingQueuedNotifier("q1")
        self._fill_queue()
        self._use_rows(MAX_ROWS_PER_HOUR)
        self.assertFalse(self.send(make_trades(2)))
        self.assertEqual((self.notifier.direct_limits_s, self.emails), ([], []))

    def test_only_what_may_be_written_counts_as_rows(self) -> None:
        for error, expected in (
            (send_failure("refused"), 0), (send_failure("not_sent"), 0),
            (self._over_the_limit(), 0), (send_failure("no_answer"), 2), (None, 4),
        ):
            with self.subTest(error=error):
                self.notifier.direct_errors = [] if error is None else [error]
                self.send(make_trades(2))
                self.assertEqual(self._row_count(), expected)

    def test_error_after_the_write_leaves_the_rows_counted(self) -> None:
        cases: list[tuple[Exception | None, int]] = [(None, 1), (send_failure("no_answer"), 3)]
        for error, first_order in cases:
            with self.subTest(error=error):
                self.notifier.direct_errors = [] if error is None else [error]
                before = self._row_count()
                with patch.object(
                    self.notifier, "release_part", side_effect=RuntimeError("bug"),
                ), self.assertRaises(RuntimeError):
                    self.send(make_trades(2, first=first_order))
                self.assertEqual(self._row_count() - before, 2)

    def test_refusal_of_the_destination_for_a_limit_is_an_answer(self) -> None:
        self.notifier.direct_errors = [self._over_the_limit()] * (MAX_UNANSWERED_SENDS + 1)
        for _ in range(MAX_UNANSWERED_SENDS + 1):
            self.assertFalse(self.send(make_trades(2)))
        self.assertEqual((self.counts(), self.given_up_rows(), self.emails), ([], [], []))
        self.assertTrue(self.send(make_trades(2)))

    def test_rows_that_cannot_be_counted_are_not_sent(self) -> None:
        with patch.object(
            OwnedTradeQueue, "count_rows", side_effect=sqlite3.OperationalError("disk is full"),
        ):
            self.assertFalse(self.send(make_trades(2)))
        self.assertEqual(self.notifier.direct_limits_s, [])

    def test_rows_that_cannot_be_given_back_change_nothing_else(self) -> None:
        """The send ends as the failure it was: the rows only stay counted."""
        self.notifier.direct_errors = [send_failure("refused")]
        with patch.object(
            OwnedTradeQueue, "give_back_rows",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.assertFalse(self.send(make_trades(2)))
        row = self._rows()["q0"]
        self.assertEqual(
            (row["state"], row["is_resent_by_engine"], row["last_error"]),
            ("failed", 1, "HTTP 503"),
        )
        self.assertEqual(self._row_count(), 2)
        self.assertEqual(
            sum("stay counted for an hour (OperationalError)" in line for line in self.log_lines),
            1,
        )


class TestWhatCountsTowardsAPause(_DirectSendTestCase):
    def _times(self) -> tuple[bool, bool]:
        """Whether a first and a last failure that count are stored."""
        with connect() as conn:
            state = OwnedTradeQueue(conn, OWNER).get_notifier_state("q0")
        return state.failing_since is not None, state.last_counted_failure_at is not None

    def test_what_the_notifier_says_counts(self) -> None:
        self.notifier.direct_errors = [send_failure("refused", "destination")]
        self.send(make_trades(2))
        self.assertEqual(self._times(), (False, False))
        self.notifier.direct_errors = [
            send_failure("refused", "destination", counts_towards_pause=True),
        ]
        self.send(make_trades(2))
        self.assertEqual(self._times(), (True, True))
        self.assertTrue(self.send(make_trades(2)))
        self.assertEqual(self._times(), (False, False))

    def test_limit_does_not(self) -> None:
        self.notifier.place_errors = [PartMustWaitError(5, reached_limit="writes_per_minute")]
        self.assertFalse(self.send(make_trades(2)))
        self.assertEqual(self._times(), (False, False))

    def test_last_send_of_trades_that_are_given_up_does(self) -> None:
        trades = make_trades(2)
        for _ in range(MAX_UNANSWERED_SENDS - 1):
            self.notifier.direct_errors = [send_failure("no_answer", "destination")]
            self.assertFalse(self.send(trades))
        self.assertEqual(self._times(), (False, False))
        self.notifier.direct_errors = [
            send_failure("no_answer", "destination", counts_towards_pause=True),
        ]
        self.assertTrue(self.send(trades))
        self.assertEqual(self._times(), (True, True))

    def test_debug_inbox_neither_counts_nor_ends_it(self) -> None:
        self.notifier.direct_errors = [RuntimeError("a bug")]
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "local-dev"}):
            self.assertFalse(self.send(make_trades(2)))
            self.assertEqual(self._times(), (False, False))
            self.notifier.prepare_errors = [
                send_failure("not_sent", "code", counts_towards_pause=True),
            ]
            self.assertFalse(self.send(make_trades(2)))
            self.assertEqual(self._times(), (False, False))
        self.notifier.direct_errors = [RuntimeError("a bug")]
        self.assertFalse(self.send(make_trades(2)))
        self.assertEqual(self._times(), (True, True))
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "local-dev"}):
            self.assertTrue(self.send(make_trades(2)))
        self.assertEqual(self._times(), (True, True))

    def test_it_is_under_way_until_it_ends_whatever_happens(self) -> None:
        def is_under_way() -> bool:
            with connect() as conn:
                return OwnedTradeQueue(conn, OWNER).is_send_under_way("q0", begun_after=0)

        seen: list[bool] = []
        self.notifier.before_write = lambda _part: seen.append(is_under_way())
        for errors in ([], [send_failure("refused")], [RuntimeError("bug")]):
            self.notifier.direct_errors = list(errors)
            self.send(make_trades(1, first=len(seen) + 1))
            self.assertFalse(is_under_way())
        self.assertEqual(seen, [True, True, True])


class TestErrorOfTheCode(_DirectSendTestCase):
    """A direct send stores no trade, but the last error of the code when its owner wants it."""

    _ERROR = CodeErrorDetail("The code failed for the trade of ZZSYMBOL", "ZZ-CODE-ERROR-TEXT", 1, (), ())

    def _saved_message(self) -> str | None:
        with connect() as conn:
            saved = OwnedTradeQueue(conn, OWNER).find_code_error("q0")
        return None if saved is None else saved.detail.message

    def _fail_with_it(self) -> None:
        self.notifier.direct_errors = [send_failure("not_sent", "trade", code_error=self._ERROR)]

    def test_is_kept_until_a_send_succeeds(self) -> None:
        self._fail_with_it()
        self.assertFalse(self.send(make_trades(1)))
        self.assertEqual(self._saved_message(), "ZZ-CODE-ERROR-TEXT")
        self.assert_nothing_of_a_trade_was_said()
        self.assertTrue(self.send(make_trades(1)))
        self.assertIsNone(self._saved_message())

    def test_is_kept_when_a_later_part_of_the_same_send_is_written(self) -> None:
        self._fail_with_it()
        self.assertFalse(self.send(make_trades(30)))
        self.assertEqual([part[0] for part in self.notifier.sent_directly], ["ORD26"])
        self.assertEqual(self._saved_message(), "ZZ-CODE-ERROR-TEXT")

    def test_that_cannot_be_stored_changes_nothing_else(self) -> None:
        self._fail_with_it()
        with patch.object(
            OwnedTradeQueue, "record_code_error", side_effect=sqlite3.OperationalError("ZZ"),
        ):
            self.assertFalse(self.send(make_trades(1)))
        self.assertTrue(any("error of its code could not be stored" in line for line in self.log_lines))
        self.assert_nothing_of_a_trade_was_said()
