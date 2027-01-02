"""Unit tests for the store of the trade queue."""

import sqlite3
import threading
from collections.abc import Sequence
from typing import cast
from unittest.mock import patch

from relay_core.deliveries.store import (
    DeliveryKey,
    OwnedDeliveries,
    SentDeliveryState,
    connect,
)
from relay_core.deliveries.trade_queue.all_owners import (
    prune_trade_queue_of_all_owners,
    truncate_write_ahead_file,
)
from relay_core.deliveries.trade_queue.limits import (
    MAX_PART_BYTES,
    MAX_PART_TRADES,
    MAX_ROWS_PER_HOUR,
    MAX_UNANSWERED_SENDS,
    SERVER_FAILURE_RETRY_DELAY_S,
    UNANSWERED_SEND_DELAYS_S,
    retry_delay_s,
    unanswered_send_delay_s,
)
from relay_core.deliveries.trade_queue.store import (
    HoldCause,
    LastProblem,
    LimitWait,
    OwnedTradeQueue,
    RecordedFailure,
    TradesToQueue,
    UnreadablePartError,
    part_place,
    split_into_parts,
)
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    IBKR,
    NOW,
    OTHER_OWNER,
    OTHER_RELAY,
    OWNER,
    OWNER_DETAIL,
    RAW_VALUE,
    TRADE_SYMBOL,
    QueueTestCase,
    RecordingQueuedNotifier,
    make_trade,
    make_trades,
)
from relay_core.deliveries.trade_queue.trade_ids import hash_trade
from relay_core.encryption.stored_value import StoredValueError, encrypt_value
from relay_core.encryption.test_support import TEST_KEY
from relay_core.user_code_sandbox.limits import MAX_CODE_BYTES, MAX_REQUEST_BYTES, MAX_TRADES
from shared import Trade


class _StoreTestCase(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.notifier = RecordingQueuedNotifier("q1")
        context = connect()
        self.conn = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.queue_store = OwnedTradeQueue(self.conn, OWNER)
        self.others_queue = OwnedTradeQueue(self.conn, OTHER_OWNER)


class TestSplitIntoParts(_StoreTestCase):
    def test_parts_of_25_in_order(self) -> None:
        parts = split_into_parts("ibkr", make_trades(60))
        self.assertEqual([count for count, _ in parts], [25, 25, 10])
        self.assertIn('"ORD1"', parts[0][1])
        self.assertIn('"ORD60"', parts[2][1])

    def test_part_stays_below_the_size_one_run_takes(self) -> None:
        large = make_trade(1).model_copy(update={"raw": {"text": "x" * (MAX_PART_BYTES // 3)}})
        parts = split_into_parts("ibkr", [large, large, large, large])
        self.assertEqual([count for count, _ in parts], [2, 2])
        for _, part_json in parts:
            self.assertLessEqual(len(part_json), MAX_PART_BYTES + 100)

    def test_trade_above_the_size_is_a_part_of_its_own(self) -> None:
        huge = make_trade(1).model_copy(update={"raw": {"text": "x" * (MAX_PART_BYTES + 1)}})
        parts = split_into_parts("ibkr", [make_trade(2), huge, make_trade(3)])
        self.assertEqual([count for count, _ in parts], [1, 1, 1])

    def test_size_is_counted_as_the_sandbox_request_counts_it(self) -> None:
        """Escaped to ASCII: a character outside it takes six bytes there."""
        accented = make_trade(1).model_copy(update={"raw": {"text": "é" * 100}})
        [(_, part_json)] = split_into_parts("ibkr", [accented])
        self.assertTrue(part_json.isascii())
        self.assertGreater(len(part_json), 600)


class TestQueueTrades(_StoreTestCase):
    def test_delivery_waits_with_its_trades_in_parts(self) -> None:
        key = self.queue(self.notifier, make_trades(30))
        row = self.delivery(key)
        self.assertEqual(
            (row["state"], row["trade_count"], row["written_trade_count"], row["queued_at"]),
            ("waiting", 30, 0, NOW),
        )
        self.assertEqual(row["keep_until"], NOW + 7 * DAY_S)
        self.assertEqual(row["next_attempt_at"], NOW)
        self.assertEqual([part["trade_count"] for part in self.parts(key)], [25, 5])
        self.assertEqual(
            row["stored_bytes"], sum(int(str(part["stored_bytes"])) for part in self.parts(key)),
        )

    def test_trades_are_stored_encrypted(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        [part] = self.parts(key)
        stored = str(part["trades"])
        self.assertNotIn(TRADE_SYMBOL, stored)
        self.assertNotIn(RAW_VALUE, stored)
        for path in self.tmp_dir.iterdir():
            self.assertNotIn(RAW_VALUE.encode(), path.read_bytes(), path.name)

    def test_part_reads_back_as_the_trades_that_were_queued(self) -> None:
        trades = make_trades(3)
        key = self.queue(self.notifier, trades)
        part = self.queue_store.read_part(key, 0)
        assert part is not None
        self.assertEqual((part.broker, part.trades, part.unanswered_send_count), ("ibkr", trades, 0))

    def test_same_delivery_is_not_queued_twice(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.queue(self.notifier, make_trades(2))
        self.assertEqual(len(self.parts(key)), 1)
        self.assertEqual(self.delivery(key)["trade_count"], 2)

    def test_trade_queued_before_is_left_out_of_another_delivery(self) -> None:
        """The poller sends what the listener queued, with newer trades and another id."""
        self.queue(self.notifier, [make_trade(1)], delivery_id="by-listener")
        key = self.queue(self.notifier, [make_trade(1), make_trade(2)], delivery_id="by-poller")
        self.assertEqual(self.delivery(key)["trade_count"], 1)
        part = self.queue_store.read_part(key, 0)
        assert part is not None
        self.assertEqual([trade.orderId for trade in part.trades], ["ORD2"])

    def test_no_row_when_every_trade_was_queued_before(self) -> None:
        self.queue(self.notifier, [make_trade(1)], delivery_id="first")
        self.queue(self.notifier, [make_trade(1)], delivery_id="second")
        self.assertEqual(self.count_rows("deliveries"), 1)

    def test_order_that_gained_a_fill_is_another_trade(self) -> None:
        self.queue(self.notifier, [make_trade(1, exec_ids=["e1", "e2"])], delivery_id="first")
        key = self.queue(
            self.notifier, [make_trade(1, exec_ids=["e1", "e2", "e3"])], delivery_id="second",
        )
        self.assertEqual(self.delivery(key)["trade_count"], 1)

    def test_order_of_the_execution_ids_does_not_matter(self) -> None:
        self.queue(self.notifier, [make_trade(1, exec_ids=["e1", "e2"])], delivery_id="first")
        self.queue(self.notifier, [make_trade(1, exec_ids=["e2", "e1"])], delivery_id="second")
        self.assertEqual(self.count_rows("deliveries"), 1)

    def test_same_trade_is_queued_for_another_notifier_relay_and_owner(self) -> None:
        self.queue(self.notifier, [make_trade(1)])
        self.queue(RecordingQueuedNotifier("q2"), [make_trade(1)])
        self.queue(self.notifier, [make_trade(1)], relay_id=OTHER_RELAY)
        self.queue(RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER), [make_trade(1)])
        self.assertEqual(self.count_rows("trade_queue_parts"), 4)

    def test_trade_repeated_in_one_payload_is_queued_once(self) -> None:
        key = self.queue(self.notifier, [make_trade(1), make_trade(1)])
        self.assertEqual(self.delivery(key)["trade_count"], 1)

    def test_delivery_given_up_is_not_queued_again(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.queue_store.end_delivery(key, error="gone", reports_loss=True, now=NOW)
        self.execute("DELETE FROM trade_queue_seen_trades")
        self.queue(self.notifier, make_trades(2))
        self.assertEqual(self.delivery(key)["state"], "failed")
        self.assertEqual(self.parts(key), [])

    def test_delivery_already_written_is_not_queued_again(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.queue_store.record_part_written(key, 0, now=NOW)
        self.execute("DELETE FROM trade_queue_seen_trades")
        self.queue(self.notifier, make_trades(2))
        self.assertEqual(self.delivery(key)["state"], "delivered")
        self.assertEqual(self.parts(key), [])

    def test_row_the_engine_sends_again_starts_over_as_waiting(self) -> None:
        """A direct send failed with every other notifier: the next send finds room."""
        key = DeliveryKey(relay_id=IBKR, delivery_id="d1", notifier_id="q1")
        OwnedDeliveries(self.conn, OWNER).record_send_outcome(
            key, notifier_name="Notifier q1", state="failed", attempts=1, error="HTTP 503",
            now=NOW - 60, is_resent_by_engine=True,
        )
        self.queue(self.notifier, make_trades(2))
        row = self.delivery(key)
        self.assertEqual((row["state"], row["is_resent_by_engine"], row["last_error"]), (
            "waiting", 0, None,
        ))
        self.assertEqual(len(self.parts(key)), 1)

    def test_skipped_row_starts_over_as_waiting(self) -> None:
        key = DeliveryKey(relay_id=IBKR, delivery_id="d1", notifier_id="q1")
        OwnedDeliveries(self.conn, OWNER).record_skipped(key, notifier_name="x", now=NOW - 60)
        self.queue(self.notifier, make_trades(1))
        self.assertEqual(self.delivery(key)["state"], "waiting")

    def test_replay_adds_its_rows_next_to_the_delivery_it_repeats(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.queue_store.record_part_written(key, 0, now=NOW)
        first = self.queue(self.notifier, make_trades(2), replay_id="r1")
        second = self.queue(self.notifier, make_trades(2), replay_id="r2")
        self.assertEqual(self.delivery(key)["state"], "delivered")
        for replay in (first, second):
            self.assertEqual(self.delivery(replay)["state"], "waiting")
            self.assertEqual(self.parts(replay)[0]["trade_count"], 2)

    def test_replay_does_not_make_a_later_delivery_look_queued(self) -> None:
        self.queue(self.notifier, [make_trade(5)], replay_id="r1")
        key = self.queue(self.notifier, [make_trade(5)], delivery_id="regular")
        self.assertEqual(self.delivery(key)["trade_count"], 1)

    def test_nothing_is_stored_for_any_notifier_when_one_cannot_be(self) -> None:
        entries = [
            TradesToQueue(
                key=DeliveryKey(relay_id=IBKR, delivery_id="d1", notifier_id=notifier_id),
                notifier_name=notifier_id, broker="ibkr", trades=make_trades(2),
                keep_until=NOW + DAY_S, has_debug_override=False,
            )
            for notifier_id in ("q1", "q2")
        ]
        real_execute = self.conn.execute

        calls = {"deliveries": 0}

        def fail_on_second_delivery(sql: str, values: Sequence[object] = ()) -> sqlite3.Cursor:
            if sql.startswith("INSERT INTO deliveries"):
                calls["deliveries"] += 1
                if calls["deliveries"] == 2:
                    raise sqlite3.OperationalError("disk is full")
            return real_execute(sql, tuple(values))

        failing = _ExecuteProxy(self.conn, fail_on_second_delivery)
        with self.assertRaises(sqlite3.OperationalError):
            OwnedTradeQueue(cast(sqlite3.Connection, failing), OWNER).queue_trades(
                entries, now=NOW,
            )
        for table in ("deliveries", "trade_queue_parts", "trade_queue_seen_trades"):
            self.assertEqual(self.count_rows(table), 0, table)

    def test_nothing_is_stored_when_a_part_cannot_be_encrypted(self) -> None:
        with patch(
            "relay_core.deliveries.trade_queue.store.encrypt_value",
            side_effect=StoredValueError("no key"),
        ), self.assertRaises(StoredValueError):
            self.queue(self.notifier, make_trades(2))
        for table in ("deliveries", "trade_queue_parts", "trade_queue_seen_trades"):
            self.assertEqual(self.count_rows(table), 0, table)

    def test_usage_counts_what_is_still_to_write(self) -> None:
        key = self.queue(self.notifier, make_trades(30))
        self.queue(RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER), make_trades(7))
        self.assertEqual(self.queue_store.get_usage().trade_count, 30)
        self.queue_store.record_part_written(key, 0, now=NOW)
        usage = self.queue_store.get_usage()
        self.assertEqual(usage.trade_count, 5)
        self.assertEqual(usage.stored_bytes, self.parts(key)[0]["stored_bytes"])
        self.assertEqual(self.others_queue.get_usage().trade_count, 7)

    def test_waiting_trades_are_counted_per_notifier_and_owner(self) -> None:
        other_notifier = RecordingQueuedNotifier("q2")
        key = self.queue(self.notifier, make_trades(30))
        self.queue(other_notifier, make_trades(3))
        self.queue(RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER), make_trades(7))
        self.queue_store.record_part_written(key, 0, now=NOW)
        counts = [
            store.count_waiting_trades(notifier_id)
            for store in (self.queue_store, self.others_queue) for notifier_id in ("q1", "q2")
        ]
        self.assertEqual(counts, [5, 3, 7, 0])
        self.queue_store.end_delivery(key, error="x", reports_loss=True, now=NOW)
        self.assertEqual(self.queue_store.count_waiting_trades("q1"), 0)


class _ExecuteProxy:
    """A connection whose ``execute`` the test replaces."""

    def __init__(self, conn: sqlite3.Connection, execute: object) -> None:
        self._conn = conn
        self.execute = execute

    def __getattr__(self, name: str) -> object:
        return getattr(self._conn, name)


class TestBeginSend(_StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.key = self.queue(self.notifier, make_trades(30))

    def _begin(
        self, part_number: int = 0, *, seen: int = 0, try_round: int = 0, now: int = NOW,
    ) -> bool:
        return self.queue_store.begin_send(
            self.key, part_number, seen_unanswered_send_count=seen, try_round=try_round, now=now,
        )

    def test_counts_the_send_before_it_happens(self) -> None:
        self.assertTrue(self._begin())
        part = self.parts(self.key)[0]
        self.assertEqual((part["unanswered_send_count"], part["sending_since"]), (1, NOW))

    def test_is_committed(self) -> None:
        self._begin()
        with connect() as other:
            (count,) = other.execute(
                "SELECT unanswered_send_count FROM trade_queue_parts WHERE part_number = 0",
            ).fetchone()
        self.assertEqual(count, 1)

    def test_second_sender_that_read_the_same_count_is_refused(self) -> None:
        self.assertTrue(self._begin(seen=0))
        self.assertFalse(self._begin(seen=0))
        self.assertEqual(self.parts(self.key)[0]["unanswered_send_count"], 1)

    def test_refused_once_the_time_is_up(self) -> None:
        self.assertFalse(self._begin(now=NOW + 7 * DAY_S))
        self.assertTrue(self._begin(now=NOW + 7 * DAY_S - 1))

    def test_refused_for_a_delivery_that_no_longer_waits(self) -> None:
        self.execute("UPDATE deliveries SET state = 'failed'")
        self.assertFalse(self._begin())

    def test_refused_for_a_part_that_is_gone(self) -> None:
        self.queue_store.record_part_written(self.key, 0, now=NOW)
        self.assertFalse(self._begin(0))

    def test_refused_for_another_owners_part(self) -> None:
        self.assertFalse(self.others_queue.begin_send(
            self.key, 0, seen_unanswered_send_count=0, try_round=0, now=NOW,
        ))
        self.assertEqual(self.parts(self.key)[0]["unanswered_send_count"], 0)


    def test_refused_once_the_notifier_was_saved_or_paused_meanwhile(self) -> None:
        self.queue_store.try_at_once("q1", now=NOW)
        self.assertFalse(self._begin(try_round=0))
        self.assertTrue(self._begin(try_round=1))
        self.queue_store.refuse_begun_attempts_without_commit("q1")
        self.conn.commit()
        self.assertFalse(self._begin(1, try_round=1))
        self.assertTrue(self._begin(1, try_round=2))


class TestEndSend(_StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.key = self.queue(self.notifier, make_trades(3))
        for seen in range(2):
            self.queue_store.begin_send(
                self.key, 0, seen_unanswered_send_count=seen, try_round=0, now=NOW,
            )

    def test_an_answer_ends_the_run_of_unanswered_sends(self) -> None:
        self.assertEqual(self.queue_store.end_send(self.key, 0, "refused"), 0)
        self.assertIsNone(self.parts(self.key)[0]["sending_since"])

    def test_send_that_never_left_is_not_counted(self) -> None:
        self.assertEqual(self.queue_store.end_send(self.key, 0, "not_sent"), 1)

    def test_send_without_an_answer_stays_counted(self) -> None:
        self.assertEqual(self.queue_store.end_send(self.key, 0, "no_answer"), 2)
        self.assertIsNone(self.parts(self.key)[0]["sending_since"])

    def test_part_that_is_gone(self) -> None:
        self.queue_store.record_part_written(self.key, 0, now=NOW)
        self.assertIsNone(self.queue_store.end_send(self.key, 0, "no_answer"))

    def test_another_owner_changes_nothing(self) -> None:
        self.assertIsNone(self.others_queue.end_send(self.key, 0, "refused"))
        self.assertEqual(self.parts(self.key)[0]["unanswered_send_count"], 2)


class TestEndOfAPart(_StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.key = self.queue(self.notifier, make_trades(60))

    def test_written_part_is_deleted_and_counted_together(self) -> None:
        self.assertTrue(self.queue_store.record_part_written(self.key, 0, now=NOW + 5))
        row = self.delivery(self.key)
        self.assertEqual((row["state"], row["written_trade_count"], row["updated_at"]), (
            "waiting", 25, NOW + 5,
        ))
        self.assertEqual([part["part_number"] for part in self.parts(self.key)], [1, 2])

    def test_written_part_is_no_longer_in_any_file(self) -> None:
        (stored,) = self.conn.execute(
            "SELECT trades FROM trade_queue_parts WHERE part_number = 0",
        ).fetchone()
        marker = stored[20:60].encode()
        self.assertTrue(any(marker in path.read_bytes() for path in self.tmp_dir.iterdir()))
        self.queue_store.record_part_written(self.key, 0, now=NOW)
        self.assertTrue(truncate_write_ahead_file(self.conn))
        for path in self.tmp_dir.iterdir():
            self.assertNotIn(marker, path.read_bytes(), path.name)

    def test_nothing_is_counted_when_the_part_cannot_be_deleted(self) -> None:
        with patch.object(
            OwnedTradeQueue, "_finish_if_no_part_is_left",
            side_effect=sqlite3.OperationalError("disk is full"),
        ), self.assertRaises(sqlite3.OperationalError):
            self.queue_store.record_part_written(self.key, 0, now=NOW)
        self.assertEqual(self.delivery(self.key)["written_trade_count"], 0)
        self.assertEqual(len(self.parts(self.key)), 3)

    def test_part_written_twice_is_counted_once(self) -> None:
        self.queue_store.record_part_written(self.key, 0, now=NOW)
        self.assertFalse(self.queue_store.record_part_written(self.key, 0, now=NOW))
        self.assertEqual(self.delivery(self.key)["written_trade_count"], 25)

    def test_delivered_with_its_last_part(self) -> None:
        for part_number in range(3):
            self.queue_store.record_part_written(self.key, part_number, now=NOW)
        row = self.delivery(self.key)
        self.assertEqual(
            (row["state"], row["written_trade_count"], row["lost_trade_count"], row["stored_bytes"]),
            ("delivered", 60, 0, 0),
        )
        self.assertIsNone(row["next_attempt_at"])

    def test_lost_part_leaves_the_others_and_the_delivery_ends_failed(self) -> None:
        self.queue_store.record_part_written(self.key, 0, now=NOW)
        self.assertTrue(self.queue_store.record_part_lost(self.key, 1, error="no answer", now=NOW))
        self.assertEqual(self.delivery(self.key)["state"], "waiting")
        self.queue_store.record_part_written(self.key, 2, now=NOW)
        row = self.delivery(self.key)
        self.assertEqual(
            (row["state"], row["written_trade_count"], row["lost_trade_count"]),
            ("failed", 35, 25),
        )
        self.assertEqual((row["is_resent_by_engine"], row["last_error"]), (0, "no answer"))
        self.assertEqual(row["is_loss_reported"], 0)

    def test_delivery_that_no_longer_waits_is_not_counted(self) -> None:
        """Its parts are deleted with it, so this cannot happen without a damaged file."""
        self.execute("UPDATE deliveries SET state = 'failed'")
        with self.assertRaises(RuntimeError):
            self.queue_store.record_part_written(self.key, 0, now=NOW)
        self.assertEqual(len(self.parts(self.key)), 3)

    def test_another_owner_ends_nothing(self) -> None:
        self.assertFalse(self.others_queue.record_part_written(self.key, 0, now=NOW))
        self.assertFalse(self.others_queue.record_part_lost(self.key, 0, error="x", now=NOW))
        self.assertEqual(len(self.parts(self.key)), 3)


class TestUnreadablePart(_StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.key = self.queue(self.notifier, make_trades(2))

    def test_changed_ciphertext(self) -> None:
        self.execute("UPDATE trade_queue_parts SET trades = substr(trades, 1, 40) || 'AAAA'")
        with self.assertRaises(UnreadablePartError) as raised:
            self.queue_store.read_part(self.key, 0)
        self.assertIsNone(raised.exception.__cause__)

    def test_part_moved_to_another_delivery(self) -> None:
        """The place is part of what is authenticated."""
        other = self.queue(self.notifier, [make_trade(9)], delivery_id="d2")
        self.execute(
            "UPDATE trade_queue_parts SET trades = (SELECT trades FROM trade_queue_parts"
            " WHERE delivery_id = 'd2') WHERE delivery_id = 'd1'",
        )
        with self.assertRaises(UnreadablePartError):
            self.queue_store.read_part(self.key, 0)
        self.assertIsNotNone(self.queue_store.read_part(other, 0))

    def test_another_owners_part_put_in_its_place(self) -> None:
        others_notifier = RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER)
        self.queue(others_notifier, [make_trade(9)])
        self.execute(
            "UPDATE trade_queue_parts SET trades = (SELECT trades FROM trade_queue_parts"
            " WHERE owner_id = ?) WHERE owner_id = ?", (OTHER_OWNER, OWNER),
        )
        with self.assertRaises(UnreadablePartError):
            self.queue_store.read_part(self.key, 0)

    def test_what_decrypts_but_is_not_a_part(self) -> None:
        for content in ('{"broker": "ibkr", "trades": [{"symbol": "X"}]}', "[]", "not json",
                        '{"broker": "nobody", "trades": []}', '{"trades": []}'):
            with self.subTest(content=content):
                stored = encrypt_value(content, part_place(OWNER, self.key, 0), TEST_KEY)
                self.execute("UPDATE trade_queue_parts SET trades = ?", (stored,))
                with self.assertRaises(UnreadablePartError) as raised:
                    self.queue_store.read_part(self.key, 0)
                self.assertNotIn("symbol", str(raised.exception))

    def test_another_owner_reads_nothing(self) -> None:
        self.assertIsNone(self.others_queue.read_part(self.key, 0))
        self.assertIsNone(self.others_queue.find_first_part_number(self.key))


class TestFailuresAndTries(_StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.key = self.queue(self.notifier, make_trades(2))

    def _fail(self, *, next_attempt_at: int | None = NOW + 60, try_round: int = 0) -> None:
        self.queue_store.record_failure(
            self.key, error="HTTP 503", owner_detail=OWNER_DETAIL,
            next_attempt_at=next_attempt_at, try_round=try_round, now=NOW,
        )

    def test_failure_is_recorded_with_its_next_try(self) -> None:
        self._fail()
        row = self.delivery(self.key)
        self.assertEqual(
            (row["state"], row["failure_count"], row["last_error"], row["next_attempt_at"]),
            ("waiting", 1, "HTTP 503", NOW + 60),
        )

    def test_owners_detail_is_stored_encrypted_and_reads_back(self) -> None:
        self._fail()
        self.assertNotIn("ZZ-CODE", str(self.delivery(self.key)["error_detail"]))
        self.assertEqual(self.queue_store.get_error_detail(self.key), OWNER_DETAIL)
        self.assertIsNone(self.others_queue.get_error_detail(self.key))

    def test_failure_of_an_attempt_from_before_a_save_does_not_delay_the_try(self) -> None:
        self.queue_store.try_at_once("q1", now=NOW + 10)
        self._fail(try_round=0)
        row = self.delivery(self.key)
        self.assertEqual((row["next_attempt_at"], row["failure_count"]), (NOW + 10, 1))

    def test_failure_that_holds_the_whole_notifier_leaves_the_delivery_due(self) -> None:
        self._fail(next_attempt_at=None)
        self.assertEqual(self.delivery(self.key)["next_attempt_at"], NOW)

    def test_detail_is_dropped_when_the_delivery_is_written(self) -> None:
        self._fail()
        self.queue_store.record_part_written(self.key, 0, now=NOW)
        row = self.delivery(self.key)
        self.assertEqual((row["state"], row["error_detail"], row["last_error"]), (
            "delivered", None, None,
        ))

    def test_try_at_once_makes_every_waiting_delivery_due(self) -> None:
        other = self.queue(self.notifier, [make_trade(7)], delivery_id="d2")
        self._fail(next_attempt_at=NOW + 3600)
        self.queue_store.record_notifier_failure(
            "q1", hold_cause="destination", try_round=0, now=NOW,
        )
        self.assertEqual(self.queue_store.try_at_once("q1", now=NOW + 5), 2)
        state = self.queue_store.get_notifier_state("q1")
        self.assertEqual((state.try_round, state.held_until, state.hold_failure_count), (
            1, None, 0,
        ))
        for key in (self.key, other):
            self.assertEqual(self.delivery(key)["next_attempt_at"], NOW + 5)

    def test_try_that_minds_unanswered_sends_changes_nothing_after_one(self) -> None:
        self._fail(next_attempt_at=NOW + 3600)
        self.queue_store.record_notifier_failure(
            "q1", hold_cause="destination", try_round=0, now=NOW,
        )
        self.assertTrue(self.queue_store.begin_send(
            self.key, 0, seen_unanswered_send_count=0, try_round=0, now=NOW,
        ))
        self.queue_store.end_send(self.key, 0, "no_answer")
        self.assertIsNone(
            self.queue_store.try_at_once("q1", now=NOW + 5, unless_send_unanswered=True),
        )
        state = self.queue_store.get_notifier_state("q1")
        self.assertEqual((state.try_round, state.held_until), (0, NOW + 60))
        self.assertEqual(self.delivery(self.key)["next_attempt_at"], NOW + 3600)
        # A save still tries at once.
        self.assertEqual(self.queue_store.try_at_once("q1", now=NOW + 5), 1)

    def test_try_that_minds_unanswered_sends_goes_on_when_every_send_was_answered(self) -> None:
        self._fail(next_attempt_at=NOW + 3600)
        self.assertTrue(self.queue_store.begin_send(
            self.key, 0, seen_unanswered_send_count=0, try_round=0, now=NOW,
        ))
        self.queue_store.end_send(self.key, 0, "refused")
        # Another owner's part without an answer, and another notifier's, do not count.
        for notifier in (
            RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER), RecordingQueuedNotifier("q2"),
        ):
            self.queue(notifier, [make_trade(1)], delivery_id="unanswered")
        self.execute(
            "UPDATE trade_queue_parts SET unanswered_send_count = 1"
            " WHERE delivery_id = 'unanswered'",
        )
        self.assertEqual(
            self.queue_store.try_at_once("q1", now=NOW + 5, unless_send_unanswered=True), 1,
        )
        self.assertEqual(self.delivery(self.key)["next_attempt_at"], NOW + 5)

    def test_try_at_once_leaves_other_notifiers_and_owners_alone(self) -> None:
        others_notifier = RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER)
        others_key = self.queue(others_notifier, [make_trade(1)])
        second = self.queue(RecordingQueuedNotifier("q2"), [make_trade(1)])
        self.execute("UPDATE deliveries SET next_attempt_at = ?", (NOW + 999,))
        self.queue_store.try_at_once("q1", now=NOW + 5)
        self.assertEqual(self.delivery(others_key, OTHER_OWNER)["next_attempt_at"], NOW + 999)
        self.assertEqual(self.delivery(second)["next_attempt_at"], NOW + 999)
        self.assertEqual(self.others_queue.get_notifier_state("q1").try_round, 0)

    def test_postponing_is_not_a_failure(self) -> None:
        self.queue_store.postpone_delivery(self.key, until=NOW + 60, try_round=0)
        row = self.delivery(self.key)
        self.assertEqual((row["next_attempt_at"], row["failure_count"]), (NOW + 60, 0))

    def test_postponing_from_before_a_save_is_not_applied(self) -> None:
        self.queue_store.try_at_once("q1", now=NOW)
        self.queue_store.postpone_delivery(self.key, until=NOW + 60, try_round=0)
        self.queue_store.postpone_deliveries(
            "q1", relay_id=None, until=NOW + 60, try_round=0, now=NOW,
        )
        self.assertEqual(self.delivery(self.key)["next_attempt_at"], NOW)

    def test_postponing_one_relay_leaves_the_others(self) -> None:
        other = self.queue(self.notifier, [make_trade(7)], relay_id=OTHER_RELAY)
        self.queue_store.postpone_deliveries(
            "q1", relay_id=OTHER_RELAY, until=NOW + 60, try_round=0, now=NOW,
        )
        self.assertEqual(self.delivery(self.key)["next_attempt_at"], NOW)
        self.assertEqual(self.delivery(other)["next_attempt_at"], NOW + 60)

    def test_postponing_does_not_shorten_a_longer_wait(self) -> None:
        self._fail(next_attempt_at=NOW + 3600)
        self.queue_store.postpone_deliveries(
            "q1", relay_id=None, until=NOW + 60, try_round=0, now=NOW,
        )
        self.assertEqual(self.delivery(self.key)["next_attempt_at"], NOW + 3600)


class TestNotifierState(_StoreTestCase):
    def _fail(
        self, cause: HoldCause | None, *, try_round: int = 0, now: int = NOW,
    ) -> RecordedFailure | None:
        return self.queue_store.record_notifier_failure(
            "q1", hold_cause=cause, try_round=try_round, now=now,
        )

    def test_new_notifier_is_not_held(self) -> None:
        state = self.queue_store.get_notifier_state("q1")
        self.assertEqual((state.try_round, state.held_until, state.first_failure_at), (0, None, None))

    def test_failures_in_a_row_hold_it_back_on_the_schedule(self) -> None:
        expected = [60, 300, 900, 3600, 21600, 21600]
        for count, delay_s in enumerate(expected, start=1):
            self.assertEqual(retry_delay_s(count), delay_s)
            self._fail("destination")
            state = self.queue_store.get_notifier_state("q1")
            self.assertEqual((state.held_until, state.hold_cause), (NOW + delay_s, "destination"))

    def test_hold_is_never_shorter_than_asked(self) -> None:
        schedule_delays_s: tuple[tuple[HoldCause, int], ...] = (
            ("destination", 60), ("server", SERVER_FAILURE_RETRY_DELAY_S),
        )
        for cause, delay_s in schedule_delays_s:
            with self.subTest(cause=cause):
                self.queue_store.record_notifier_success("q1", now=NOW)
                self.queue_store.record_notifier_failure(
                    "q1", hold_cause=cause, try_round=0, now=NOW, min_hold_s=delay_s + 840,
                )
                self.assertEqual(
                    self.queue_store.get_notifier_state("q1").held_until, NOW + delay_s + 840,
                )

    def test_longer_hold_of_the_schedule_is_kept(self) -> None:
        for _ in range(5):
            self.queue_store.record_notifier_failure(
                "q1", hold_cause="destination", try_round=0, now=NOW, min_hold_s=900,
            )
        self.assertEqual(self.queue_store.get_notifier_state("q1").held_until, NOW + 21600)

    def test_sends_without_an_answer_wait_fifteen_minutes_then_an_hour(self) -> None:
        self.assertEqual(len(UNANSWERED_SEND_DELAYS_S), MAX_UNANSWERED_SENDS - 1)
        self.assertEqual(
            [unanswered_send_delay_s(count) for count in (1, 2, 3)], [900, 3600, 3600],
        )
        with self.assertRaises(ValueError):
            unanswered_send_delay_s(0)

    def test_only_the_first_failure_since_a_success_says_so(self) -> None:
        first = self._fail("code")
        second = self._fail("code")
        self.queue_store.record_notifier_success("q1", now=NOW)
        third = self._fail("code")
        self.assertEqual(
            [recorded is not None and recorded.is_first_failure for recorded in (first, second, third)],
            [True, False, True],
        )

    def test_failure_of_one_trade_does_not_hold_the_notifier(self) -> None:
        self._fail(None)
        state = self.queue_store.get_notifier_state("q1")
        self.assertEqual((state.held_until, state.hold_failure_count, state.first_failure_at), (
            None, 0, NOW,
        ))

    def test_server_failure_holds_for_a_minute_and_is_not_the_notifiers(self) -> None:
        recorded = self._fail("server")
        state = self.queue_store.get_notifier_state("q1")
        self.assertEqual(
            (state.held_until, state.hold_cause, state.hold_failure_count, state.first_failure_at),
            (NOW + SERVER_FAILURE_RETRY_DELAY_S, "server", 0, None),
        )
        self.assertIsNotNone(recorded)
        self.assertFalse(recorded is not None and recorded.is_first_failure)

    def test_success_ends_the_hold(self) -> None:
        self._fail("destination")
        self.queue_store.record_notifier_success("q1", now=NOW + 9)
        state = self.queue_store.get_notifier_state("q1")
        self.assertEqual((state.held_until, state.hold_failure_count, state.first_failure_at), (
            None, 0, None,
        ))

    def test_failure_from_before_a_save_is_not_recorded(self) -> None:
        self.queue_store.try_at_once("q1", now=NOW)
        self.assertIsNone(self._fail("destination", try_round=0))
        self.assertIsNone(self.queue_store.get_notifier_state("q1").held_until)

    def test_another_owners_notifier_with_the_same_id_is_untouched(self) -> None:
        self._fail("destination")
        self.assertIsNone(self.others_queue.get_notifier_state("q1").held_until)
        self.others_queue.record_notifier_success("q1", now=NOW)
        self.assertIsNotNone(self.queue_store.get_notifier_state("q1").held_until)


class TestEndingAndKeeping(_StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.key = self.queue(self.notifier, make_trades(30))
        self.queue_store.record_part_written(self.key, 0, now=NOW)

    def test_ended_delivery_loses_what_was_not_written(self) -> None:
        self.assertTrue(
            self.queue_store.end_delivery(self.key, error="gone", reports_loss=True, now=NOW + 1),
        )
        row = self.delivery(self.key)
        self.assertEqual(
            (row["state"], row["written_trade_count"], row["lost_trade_count"], row["last_error"]),
            ("failed", 25, 5, "gone"),
        )
        self.assertEqual((row["is_resent_by_engine"], row["is_loss_reported"]), (0, 0))
        self.assertEqual(self.parts(self.key), [])

    def test_ending_without_an_email_marks_the_loss_as_reported(self) -> None:
        self.queue_store.end_delivery(self.key, error="gone", reports_loss=False, now=NOW)
        self.assertEqual(self.delivery(self.key)["is_loss_reported"], 1)

    def test_ending_twice_changes_nothing(self) -> None:
        self.queue_store.end_delivery(self.key, error="first", reports_loss=True, now=NOW)
        self.assertFalse(
            self.queue_store.end_delivery(self.key, error="second", reports_loss=True, now=NOW),
        )
        self.assertEqual(self.delivery(self.key)["last_error"], "first")

    def test_ending_a_notifier_ends_its_waiting_deliveries_only(self) -> None:
        second = self.queue(self.notifier, [make_trade(100)], delivery_id="d2")
        other_notifier = self.queue(RecordingQueuedNotifier("q2"), [make_trade(100)])
        others = self.queue(RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER), [make_trade(100)])
        self.assertEqual(self.queue_store.end_deliveries_of_notifier(
            "q1", error="Notifier was deleted", reports_loss=False, now=NOW,
        ), 2)
        self.assertEqual(self.delivery(second)["state"], "failed")
        self.assertEqual(self.parts(self.key) + self.parts(second), [])
        self.assertEqual(self.delivery(other_notifier)["state"], "waiting")
        self.assertEqual(len(self.parts(other_notifier)), 1)
        self.assertEqual(self.delivery(others, OTHER_OWNER)["state"], "waiting")
        self.assertEqual(len(self.parts(others, OTHER_OWNER)), 1)

    def test_days_apply_from_when_each_delivery_was_queued(self) -> None:
        self.clock.advance(3600)
        later = self.queue(self.notifier, [make_trade(100)], delivery_id="d2")
        self.assertEqual(self.queue_store.apply_keep_unsent_days("q1", 2), 2)
        self.assertEqual(self.delivery(self.key)["keep_until"], NOW + 2 * DAY_S)
        self.assertEqual(self.delivery(later)["keep_until"], NOW + 3600 + 2 * DAY_S)
        self.assertEqual(self.queue_store.apply_keep_unsent_days("q1", 2), 0)
        self.assertEqual(self.queue_store.apply_keep_unsent_days("q1", 30), 2)
        self.assertEqual(self.delivery(self.key)["keep_until"], NOW + 30 * DAY_S)

    def test_days_that_are_applied_already_take_no_write_lock(self) -> None:
        """The upkeep applies them every minute."""
        statements: list[str] = []
        self.conn.set_trace_callback(statements.append)
        self.addCleanup(self.conn.set_trace_callback, None)
        self.assertEqual(self.queue_store.apply_keep_unsent_days("q1", 7), 0)
        self.assertEqual(self.queue_store.apply_keep_unsent_days("no-trades", 2), 0)
        self.assertEqual(
            [statement for statement in statements if not statement.startswith("SELECT")], [],
        )
        self.assertEqual(self.queue_store.apply_keep_unsent_days("q1", 2), 1)
        self.assertIn("BEGIN IMMEDIATE", statements)

    def test_days_do_not_change_a_delivery_that_ended(self) -> None:
        ended = self.queue(self.notifier, [make_trade(100)], delivery_id="ended")
        self.queue_store.end_delivery(ended, error="gone", reports_loss=True, now=NOW)
        self.assertEqual(self.queue_store.apply_keep_unsent_days("q1", 2), 1)
        self.assertEqual(self.delivery(ended)["keep_until"], NOW + 7 * DAY_S)

    def test_days_of_another_owner_or_notifier_are_untouched(self) -> None:
        others = self.queue(RecordingQueuedNotifier("q1", owner_id=OTHER_OWNER), [make_trade(1)])
        second = self.queue(RecordingQueuedNotifier("q2"), [make_trade(1)])
        self.queue_store.apply_keep_unsent_days("q1", 0)
        self.assertEqual(self.delivery(others, OTHER_OWNER)["keep_until"], NOW + 7 * DAY_S)
        self.assertEqual(self.delivery(second)["keep_until"], NOW + 7 * DAY_S)

    def test_forgetting_a_notifier_keeps_its_delivery_rows(self) -> None:
        self.queue_store.record_notifier_failure("q1", hold_cause="code", try_round=0, now=NOW)
        self.queue_store.record_email("q1", "first_failure", now=NOW)
        self.others_queue.record_email("q1", "first_failure", now=NOW)
        self.queue_store.forget_notifier("q1")
        self.assertEqual(self.count_rows("trade_queue_notifiers"), 0)
        self.assertEqual(self.count_rows("trade_queue_seen_trades"), 0)
        self.assertEqual(self.count_rows("trade_queue_emails"), 1)
        self.assertEqual(self.delivery(self.key)["state"], "waiting")


class TestEmailsAndLosses(_StoreTestCase):
    def test_email_is_due_again_after_its_interval(self) -> None:
        def is_due(now: int) -> bool:
            return self.queue_store.is_email_due(
                "q1", "trades_not_delivered", interval_s=DAY_S, now=now,
            )

        self.assertTrue(is_due(NOW))
        self.queue_store.record_email("q1", "trades_not_delivered", now=NOW)
        self.assertFalse(is_due(NOW + DAY_S - 1))
        self.assertTrue(is_due(NOW + DAY_S))
        self.assertTrue(self.queue_store.is_email_due(
            "q1", "first_failure", interval_s=DAY_S, now=NOW,
        ))
        self.assertTrue(self.others_queue.is_email_due(
            "q1", "trades_not_delivered", interval_s=DAY_S, now=NOW,
        ))

    def test_losses_are_summed_until_they_are_reported(self) -> None:
        for number in range(3):
            key = self.queue(self.notifier, make_trades(2, first=number * 10), delivery_id=f"d{number}")
            self.queue_store.end_delivery(key, error="late", reports_loss=True, now=NOW)
        quiet = self.queue(self.notifier, make_trades(1, first=90), delivery_id="quiet")
        self.queue_store.end_delivery(quiet, error="deleted", reports_loss=False, now=NOW)
        summary = self.queue_store.summarise_unreported_losses("q1")
        self.assertEqual((summary.delivery_count, summary.lost_trade_count), (3, 6))
        self.queue_store.record_losses_reported(summary)
        self.assertEqual(self.queue_store.summarise_unreported_losses("q1").delivery_count, 0)

    def test_another_owner_cannot_mark_losses_as_reported(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.queue_store.end_delivery(key, error="late", reports_loss=True, now=NOW)
        summary = self.queue_store.summarise_unreported_losses("q1")
        self.assertEqual(self.others_queue.summarise_unreported_losses("q1").delivery_count, 0)
        self.others_queue.record_losses_reported(summary)
        self.assertEqual(self.queue_store.summarise_unreported_losses("q1").delivery_count, 1)

    def test_webhook_failures_are_not_losses_of_the_queue(self) -> None:
        OwnedDeliveries(self.conn, OWNER).record_send_outcome(
            DeliveryKey(relay_id=IBKR, delivery_id="w", notifier_id="q1"),
            notifier_name="x", state="failed", attempts=1, error="HTTP 400", now=NOW,
        )
        self.assertEqual(self.queue_store.summarise_unreported_losses("q1").delivery_count, 0)


class TestSendOutcomeOverARowOfTheQueue(_StoreTestCase):
    """A dispatch never writes over a row of the queue: only the queue ends it."""

    def setUp(self) -> None:
        super().setUp()
        self.key = self.queue(self.notifier, make_trades(2))
        self.deliveries = OwnedDeliveries(self.conn, OWNER)

    def _record(self, state: SentDeliveryState, *, is_resent_by_engine: bool = False) -> None:
        self.deliveries.record_send_outcome(
            self.key, notifier_name="Another name", state=state, attempts=1,
            error=None if state == "delivered" else "HTTP 503", now=NOW + 60,
            is_resent_by_engine=is_resent_by_engine,
        )

    def test_waiting_row_is_not_recorded_as_delivered(self) -> None:
        before = self.delivery(self.key)
        self._record("delivered")
        self.assertEqual(self.delivery(self.key), before)
        self.assertEqual(len(self.parts(self.key)), 1)

    def test_waiting_row_is_not_recorded_as_failed(self) -> None:
        before = self.delivery(self.key)
        self._record("failed", is_resent_by_engine=True)
        self.assertEqual(self.delivery(self.key), before)

    def test_row_the_queue_gave_up_on_keeps_its_loss_to_report(self) -> None:
        self.queue_store.end_delivery(self.key, error="late", reports_loss=True, now=NOW)
        before = self.delivery(self.key)
        self._record("failed", is_resent_by_engine=True)
        self._record("delivered")
        self.assertEqual(self.delivery(self.key), before)
        self.assertEqual(self.queue_store.summarise_unreported_losses("q1").delivery_count, 1)

    def test_row_the_queue_wrote_stays_delivered(self) -> None:
        self.queue_store.record_part_written(self.key, 0, now=NOW)
        before = self.delivery(self.key)
        self._record("failed")
        self.assertEqual(self.delivery(self.key), before)

    def test_retry_is_refused_and_not_silently_dropped(self) -> None:
        before = self.delivery(self.key)
        with self.assertRaisesRegex(RuntimeError, "belongs to the trade queue"):
            self.deliveries.record_send_outcome(
                self.key, notifier_name="x", state="retrying", attempts=1, error="HTTP 503",
                now=NOW + 60, payload_json="{}", next_attempt_at=NOW + 120,
            )
        self.assertEqual(self.delivery(self.key), before)

    def test_another_owners_row_of_the_same_key_is_written(self) -> None:
        OwnedDeliveries(self.conn, OTHER_OWNER).record_send_outcome(
            self.key, notifier_name="x", state="delivered", attempts=1, error=None, now=NOW,
        )
        self.assertEqual(self.delivery(self.key)["state"], "waiting")
        self.assertEqual(self.delivery(self.key, OTHER_OWNER)["state"], "delivered")


class TestFindTradesNotHandled(_StoreTestCase):
    def _find(self, key: DeliveryKey, trades: Sequence[Trade]) -> list[str] | None:
        found = self.queue_store.find_trades_not_handled(key, "ibkr", trades)
        return None if found is None else [trade.orderId for trade in found]

    def test_delivery_that_waits_is_already_handled(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.assertIsNone(self._find(key, make_trades(2)))

    def test_delivery_the_queue_gave_up_on_is_already_handled(self) -> None:
        key = self.queue(self.notifier, make_trades(2))
        self.queue_store.end_delivery(key, error="late", reports_loss=True, now=NOW)
        self.assertIsNone(self._find(key, make_trades(2)))

    def test_trades_seen_under_another_delivery_are_left_out(self) -> None:
        self.queue(self.notifier, make_trades(2))
        other = DeliveryKey(relay_id=IBKR, delivery_id="d2", notifier_id="q1")
        self.assertEqual(self._find(other, make_trades(3)), ["ORD3"])
        self.assertEqual(self._find(other, make_trades(2)), [])

    def test_row_the_engine_sends_again_is_not_handled(self) -> None:
        key = DeliveryKey(relay_id=IBKR, delivery_id="d1", notifier_id="q1")
        OwnedDeliveries(self.conn, OWNER).record_send_outcome(
            key, notifier_name="x", state="failed", attempts=1, error="HTTP 503", now=NOW,
            is_resent_by_engine=True,
        )
        self.assertEqual(self._find(key, make_trades(1)), ["ORD1"])


class TestFindLastProblem(_StoreTestCase):
    def _fail(self, key: DeliveryKey, *, detail: str, now: int) -> None:
        self.queue_store.record_failure(
            key, error="HTTP 503", owner_detail=detail, next_attempt_at=now + 60, try_round=0,
            now=now,
        )

    def _message(self) -> str | None:
        problem = self.queue_store.find_last_problem("q1")
        return None if problem is None else problem.message

    def test_none_while_nothing_failed(self) -> None:
        self.assertIsNone(self._message())
        key = self.queue(self.notifier, make_trades(1))
        self.assertIsNone(self._message())
        self.queue_store.record_part_written(key, 0, now=NOW)
        self.assertIsNone(self._message())

    def test_latest_failure_of_what_waits_with_its_detail(self) -> None:
        first = self.queue(self.notifier, [make_trade(1)], delivery_id="first")
        second = self.queue(self.notifier, [make_trade(2)], delivery_id="second")
        self._fail(second, detail="newer", now=NOW + 20)
        self._fail(first, detail="older", now=NOW + 10)
        problem = self.queue_store.find_last_problem("q1")
        self.assertEqual(problem, LastProblem(
            is_server_problem=False, message="newer", at=NOW + 20,
        ))
        self.assertNotIn("newer", repr(problem))

    def test_over_once_the_trades_are_written(self) -> None:
        key = self.queue(self.notifier, [make_trade(1)])
        self._fail(key, detail="x", now=NOW)
        self.queue_store.record_part_written(key, 0, now=NOW + 5)
        self.assertIsNone(self._message())

    def test_last_delivery_that_was_lost(self) -> None:
        key = self.queue(self.notifier, [make_trade(1)])
        self.queue_store.end_delivery(key, error="Its time is up", reports_loss=True, now=NOW)
        self.assertEqual(self._message(), "Its time is up")

    def test_server_failure_holds_no_text(self) -> None:
        self.queue_store.record_notifier_failure(
            "q1", hold_cause="server", try_round=0, now=NOW,
        )
        self.assertEqual(self.queue_store.find_last_problem("q1"), LastProblem(
            is_server_problem=True, message="", at=NOW,
        ))

    def test_server_failure_keeps_its_time_in_a_longer_hold(self) -> None:
        self.queue_store.record_notifier_failure(
            "q1", hold_cause="server", try_round=0, now=NOW, min_hold_s=900,
        )
        problem = self.queue_store.find_last_problem("q1")
        self.assertEqual(None if problem is None else problem.at, NOW)

    def test_problem_of_a_delivery_is_found_behind_a_server_problem(self) -> None:
        self.assertIsNone(self.queue_store.find_last_delivery_problem("q1"))
        self._fail(self.queue(self.notifier, [make_trade(1)]), detail="x", now=NOW)
        self.queue_store.record_notifier_failure(
            "q1", hold_cause="server", try_round=0, now=NOW + 5,
        )
        behind = LastProblem(is_server_problem=False, message="x", at=NOW)
        self.assertEqual(self.queue_store.find_last_delivery_problem("q1"), behind)
        # A try ends the hold before anything is tried.
        self.queue_store.try_at_once("q1", now=NOW + 10)
        self.assertEqual(self.queue_store.find_last_problem("q1"), behind)

    def test_another_owner_finds_nothing(self) -> None:
        self._fail(self.queue(self.notifier, [make_trade(1)]), detail="x", now=NOW)
        self.assertIsNone(self.others_queue.find_last_problem("q1"))
        self.assertIsNone(self.others_queue.find_last_delivery_problem("q1"))


class TestWhatARetryCanBecome(_StoreTestCase):
    def test_retry_of_a_webhook_never_ends_as_waiting(self) -> None:
        key = DeliveryKey(relay_id=IBKR, delivery_id="w", notifier_id="n1")
        deliveries = OwnedDeliveries(self.conn, OWNER)
        deliveries.record_send_outcome(
            key, notifier_name="x", state="retrying", attempts=1, error="HTTP 503", now=NOW,
            payload_json="{}", next_attempt_at=NOW + 60,
        )
        with self.assertRaisesRegex(RuntimeError, "never ends as a waiting"):
            deliveries.record_retry_outcome(
                key, state="waiting", was_sent=True, error=None, now=NOW,
            )
        self.assertEqual(deliveries.get_delivery_states(IBKR, "w"), {"n1": "retrying"})


class TestTradeHash(_StoreTestCase):
    def test_same_identifiers_of_another_broker_are_another_trade(self) -> None:
        trade = make_trade(1)
        self.assertNotEqual(hash_trade("ibkr", trade), hash_trade("kraken", trade))
        self.assertEqual(hash_trade("ibkr", trade), hash_trade("ibkr", make_trade(1)))
        self.assertNotEqual(hash_trade("ibkr", trade), hash_trade("ibkr", make_trade(2)))

    def test_hash_holds_no_value_of_the_trade(self) -> None:
        changed = make_trade(1).model_copy(update={"price": 1.0, "volume": -9.0, "symbol": "X"})
        self.assertEqual(hash_trade("ibkr", make_trade(1)), hash_trade("ibkr", changed))


class TestLimits(_StoreTestCase):
    def test_part_holds_what_one_run_of_the_code_takes(self) -> None:
        self.assertEqual(MAX_PART_TRADES, MAX_TRADES)
        self.assertLess(MAX_PART_BYTES + MAX_CODE_BYTES * 6 + 4096, MAX_REQUEST_BYTES)


class TestRowsPerHour(_StoreTestCase):
    """``NOW`` is the first second of a minute."""

    def _count(self, row_count: int, *, now: int = NOW) -> int | None:
        return self.queue_store.count_rows(row_count, now=now)

    def test_exact_edge(self) -> None:
        self.assertIsNone(self._count(MAX_ROWS_PER_HOUR - 25))
        self.assertIsNotNone(self._count(26))
        self.assertIsNone(self._count(25))
        self.assertIsNotNone(self._count(1))

    def test_rows_count_until_the_whole_minute_is_an_hour_old(self) -> None:
        self.assertEqual(NOW % 60, 0)
        self._count(MAX_ROWS_PER_HOUR, now=NOW + 59)
        self.assertEqual(self._count(1, now=NOW + 59), NOW + 61 * 60)
        self.assertEqual(self._count(1, now=NOW + 61 * 60 - 1), NOW + 61 * 60)
        self.assertIsNone(self._count(1, now=NOW + 61 * 60))

    def test_time_is_when_there_is_room_for_all_of_them(self) -> None:
        self._count(10, now=NOW)
        self._count(10, now=NOW + 60)
        self._count(MAX_ROWS_PER_HOUR - 20, now=NOW + 120)
        self.assertEqual(self._count(10, now=NOW + 180), NOW + 61 * 60)
        self.assertEqual(self._count(11, now=NOW + 180), NOW + 62 * 60)
        self.assertEqual(self._count(21, now=NOW + 180), NOW + 63 * 60)

    def test_refused_rows_are_not_counted(self) -> None:
        self._count(MAX_ROWS_PER_HOUR - 1)
        for _ in range(3):
            self.assertIsNotNone(self._count(2))
        self.assertIsNone(self._count(1))

    def test_rows_given_back_make_room_in_the_minute_they_were_counted_in(self) -> None:
        self._count(MAX_ROWS_PER_HOUR)
        self.queue_store.give_back_rows(5, counted_at=NOW + 59)
        self.assertIsNone(self._count(5, now=NOW + 120))
        self.assertIsNotNone(self._count(1, now=NOW + 120))
        # Never more than what was counted.
        self.queue_store.give_back_rows(99, counted_at=NOW + 120)
        self.assertIsNone(self._count(5, now=NOW + 120))
        self.assertIsNotNone(self._count(1, now=NOW + 120))

    def test_another_owner_has_an_hour_of_their_own(self) -> None:
        self._count(MAX_ROWS_PER_HOUR)
        self.assertIsNone(self.others_queue.count_rows(MAX_ROWS_PER_HOUR, now=NOW))
        self.others_queue.give_back_rows(MAX_ROWS_PER_HOUR, counted_at=NOW)
        self.assertIsNotNone(self._count(1))

    def test_many_threads_never_pass_it(self) -> None:
        counted: list[int] = []

        def count_parts() -> None:
            with connect() as conn:
                queue = OwnedTradeQueue(conn, OWNER)
                while queue.count_rows(7, now=NOW) is None:
                    counted.append(7)

        threads = [threading.Thread(target=count_parts) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(counted), MAX_ROWS_PER_HOUR // 7 * 7)

    def test_more_rows_than_the_limit_can_never_be_written(self) -> None:
        with self.assertRaises(RuntimeError):
            self._count(MAX_ROWS_PER_HOUR + 1)

    def test_pruning_leaves_the_minutes_that_count(self) -> None:
        self._count(MAX_ROWS_PER_HOUR - 1, now=NOW)
        for now, room_at in ((NOW + 61 * 60 - 1, NOW + 61 * 60), (NOW + 61 * 60, None)):
            prune_trade_queue_of_all_owners(
                self.conn, now=now, seen_trade_days=30, code_run_days=30, code_error_days=30,
            )
            self.assertEqual(self._count(2, now=now), room_at)
        self.assertEqual(self.count_rows("trade_queue_row_counts"), 1)


class TestWaits(_StoreTestCase):
    def test_wait_keeps_the_failures_in_a_row(self) -> None:
        self.queue_store.record_notifier_failure(
            "q1", hold_cause="destination", try_round=0, now=NOW,
        )
        before = self.queue_store.get_notifier_state("q1")
        self.queue_store.hold_for_wait(
            "q1", cause="writes_per_minute", until=NOW + 90, try_round=0, now=NOW + 60,
        )
        state = self.queue_store.get_notifier_state("q1")
        self.assertEqual((state.held_until, state.hold_cause), (NOW + 90, "writes_per_minute"))
        self.assertEqual(
            (state.hold_failure_count, state.first_failure_at, state.last_failure_at),
            (before.hold_failure_count, before.first_failure_at, before.last_failure_at),
        )

    def test_wait_lasts_a_second_at_least(self) -> None:
        self.queue_store.hold_for_wait("q1", cause="turn", until=NOW, try_round=0, now=NOW)
        self.assertEqual(self.queue_store.get_notifier_state("q1").held_until, NOW + 1)

    def test_save_ends_it_and_an_attempt_that_began_before_does_not_bring_it_back(self) -> None:
        self.queue(self.notifier, make_trades(1))

        def hold() -> None:
            self.queue_store.hold_for_wait(
                "q1", cause="rows_per_hour", until=NOW + 600, try_round=0, now=NOW,
            )

        hold()
        self.assertIsNotNone(self.queue_store.find_limit_wait("q1", now=NOW))
        self.queue_store.try_at_once("q1", now=NOW)
        self.assertIsNone(self.queue_store.find_limit_wait("q1", now=NOW))
        hold()
        self.assertIsNone(self.queue_store.find_limit_wait("q1", now=NOW))

    def test_limit_that_is_waited_for(self) -> None:
        self.assertIsNone(self.queue_store.find_limit_wait("q1", now=NOW))
        self.queue_store.hold_for_wait(
            "q1", cause="rows_per_hour", until=NOW + 600, try_round=0, now=NOW,
        )
        self.assertEqual(
            self.queue_store.find_limit_wait("q1", now=NOW + 599),
            LimitWait(limit="rows_per_hour", until=NOW + 600),
        )
        self.assertIsNone(self.queue_store.find_limit_wait("q1", now=NOW + 600))
        self.assertIsNone(self.others_queue.find_limit_wait("q1", now=NOW))

    def test_turn_and_failures_are_no_limit(self) -> None:
        self.queue_store.hold_for_wait("q1", cause="turn", until=NOW + 5, try_round=0, now=NOW)
        self.assertIsNone(self.queue_store.find_limit_wait("q1", now=NOW))
        self.queue_store.record_notifier_failure("q2", hold_cause="code", try_round=0, now=NOW)
        self.assertIsNone(self.queue_store.find_limit_wait("q2", now=NOW))


class TestFailingTowardsAPause(_StoreTestCase):
    def _times(self) -> tuple[int | None, int | None, int | None]:
        state = self.queue_store.get_notifier_state("q1")
        return (
            state.failing_since, state.last_counted_failure_at, state.pause_warning_due_since,
        )

    def _fail(self, now: int = NOW, *, try_round: int = 0) -> None:
        self.queue_store.record_counted_failure("q1", try_round=try_round, now=now)

    def test_first_and_last_failure_are_kept(self) -> None:
        for now in (NOW, NOW + 60, NOW + 7200):
            self._fail(now)
        self.assertEqual(self._times(), (NOW, NOW + 7200, None))
        # The schedule of the queue is another matter.
        state = self.queue_store.get_notifier_state("q1")
        self.assertEqual((state.held_until, state.hold_failure_count), (None, 0))
        self.assertIsNone(self.others_queue.get_notifier_state("q1").failing_since)

    def test_failure_of_an_attempt_that_began_before_a_save_does_not_count(self) -> None:
        self.queue_store.try_at_once("q1", now=NOW)
        self._fail(try_round=0)
        self.assertEqual(self._times(), (None, None, None))
        self._fail(try_round=1)
        self.assertEqual(self._times(), (NOW, NOW, None))

    def test_failure_of_an_attempt_that_began_before_a_requested_try_counts(self) -> None:
        """A request repairs nothing, so the attempt under way is the try that was asked for."""
        self.queue_store.try_at_once("q1", now=NOW, unless_send_unanswered=True)
        self._fail(try_round=0)
        self.assertEqual(self._times(), (NOW, NOW, None))
        recorded = self.queue_store.record_notifier_failure(
            "q1", hold_cause="code", try_round=0, now=NOW,
        )
        self.assertIsNotNone(recorded)
        self.assertEqual(self.queue_store.get_notifier_state("q1").held_until, NOW + 60)

    def test_save_forgets_the_last_failure_only_and_a_request_nothing(self) -> None:
        self._fail()
        self.queue_store.set_pause_warning_due_since("q1", NOW + 5)
        self.queue_store.try_at_once("q1", now=NOW, unless_send_unanswered=True)
        self.assertEqual(self._times(), (NOW, NOW, NOW + 5))
        self.queue_store.try_at_once("q1", now=NOW)
        self.assertEqual(self._times(), (NOW, None, NOW + 5))

    def test_turning_it_on_forgets_all_and_its_next_failure_is_a_first_one(self) -> None:
        self._fail()
        self.queue_store.record_notifier_failure(
            "q1", hold_cause=None, try_round=0, now=NOW,
        )
        self.queue_store.try_at_once("q1", now=NOW, is_turned_on=True)
        self.assertEqual(self._times(), (None, None, None))
        recorded = self.queue_store.record_notifier_failure(
            "q1", hold_cause=None, try_round=1, now=NOW,
        )
        self.assertTrue(recorded is not None and recorded.is_first_failure)

    def test_written_part_forgets_all_unless_it_went_to_the_debug_inbox(self) -> None:
        for has_debug_override, expected in ((True, (NOW, NOW, None)), (False, (None, None, None))):
            self._fail()
            key = self.queue(
                self.notifier, [make_trade(1 + int(has_debug_override))],
                delivery_id=f"debug-{has_debug_override}", has_debug_override=has_debug_override,
            )
            self.queue_store.record_part_written(key, 0, now=NOW)
            self.assertEqual(self._times(), expected)

    def test_lost_part_forgets_nothing(self) -> None:
        self._fail()
        key = self.queue(self.notifier, [make_trade(1)])
        self.queue_store.record_part_lost(key, 0, error="No answer", now=NOW)
        self.assertEqual(self._times(), (NOW, NOW, None))

    def test_no_warning_is_stored_for_one_that_does_not_fail(self) -> None:
        self.queue_store.try_at_once("q1", now=NOW)
        self.queue_store.set_pause_warning_due_since("q1", NOW)
        self.assertEqual(self._times(), (None, None, None))
