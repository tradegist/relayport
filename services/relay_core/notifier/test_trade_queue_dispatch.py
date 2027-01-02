"""Unit tests for notify() with a queued notifier: what it does, and whether the fills are marked.

A call that returns normally is one after which the engine marks the fills;
one that raises leaves them unmarked, and the engine sends them again.
"""

import contextlib
import os
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from typing import Any
from unittest.mock import patch

from pydantic import BaseModel

from relay_core.deliveries.recorder import PausedNotifier, RetryNotQueuedError
from relay_core.deliveries.store import DeliveryKey, connect
from relay_core.deliveries.trade_queue.limits import MAX_WAITING_BYTES, MAX_WAITING_TRADES
from relay_core.deliveries.trade_queue.queueing import (
    OWNER_DIRECT_SENDS,
    DirectSendTurnNotTakenError,
    DispatchedTrades,
    NotifierToQueue,
    TradeQueueDispatch,
    TradesNotQueuedError,
)
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    IBKR,
    OTHER_OWNER,
    OWNER,
    QueueTestCase,
    RecordingQueuedNotifier,
    make_payload,
    make_trade,
    make_trades,
    record_database_work,
    send_failure,
)
from relay_core.notifier import (
    NotificationError,
    NotifierOwnerMismatchError,
    is_transient_failure,
    notify,
)
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.queued_notifier import (
    DIRECT_SEND_LIMIT_S,
    DIRECT_SEND_TURN_WAIT_S,
    QueuedNotifier,
    QueuedTrade,
    SendKind,
)
from relay_core.notifier.test_support import not_reached, rejected_with
from relay_core.owner_id import OwnerId


class _Webhook(BaseNotifier):
    """Stands for a webhook notifier: sent at once, fails with the given errors."""

    name = "fake-webhook"

    def __init__(self, notifier_id: str = "w1", *, errors: Sequence[Exception] = ()) -> None:
        super().__init__(
            instance_label=notifier_id, display_name=f"Webhook {notifier_id}", owner_id=OWNER,
        )
        self.errors = list(errors)
        self.sent: list[BaseModel] = []

    @property
    def destination(self) -> str:
        return "https://example.com/…"

    def send(self, payload: BaseModel) -> None:
        self.sent.append(payload)
        if self.errors:
            raise self.errors.pop(0)


class _DispatchTestCase(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("DELIVERY_RETRY_DELAYS_S", None)
        audit_patcher = patch("relay_core.notifier.log_payload")
        audit_patcher.start()
        self.addCleanup(audit_patcher.stop)
        woken = patch("relay_core.notifier.wake_trade_queue")
        self.wake = woken.start()
        self.addCleanup(woken.stop)
        # notify() reads the real time: the worker of these tests must agree with it.
        self.clock.now = int(time.time())
        self.queued = RecordingQueuedNotifier("q1")
        self.webhook = _Webhook("w1")
        self.payload = make_payload(*make_trades(2))

    def _notify(
        self,
        notifiers: Sequence[BaseNotifier],
        payload: BaseModel | None = None,
        *,
        paused: Sequence[PausedNotifier] = (),
        send_kind: SendKind = "regular",
        record_deliveries: bool = True,
    ) -> None:
        notify(
            list(notifiers), payload or self.payload, retry_delay_ms=0,
            relay_id=IBKR, owner_id=OWNER, record_deliveries=record_deliveries,
            paused_notifiers=paused, send_kind=send_kind,
        )

    def _rows(self) -> dict[str, dict[str, Any]]:
        """Delivery rows by notifier id. For the tests with one delivery per notifier."""
        with connect() as conn:
            conn.row_factory = sqlite3.Row
            return {
                row["notifier_id"]: dict(row)
                for row in conn.execute("SELECT * FROM deliveries ORDER BY rowid")
            }

    def _states(self) -> dict[str, str]:
        return {notifier_id: row["state"] for notifier_id, row in self._rows().items()}

    def _fill_queue(self, *, trade_count: int = MAX_WAITING_TRADES) -> None:
        """Make the owner's queue hold *trade_count* waiting trades, without storing them."""
        self.queue(RecordingQueuedNotifier("filler"), [make_trade(999_999)], delivery_id="filler")
        self.execute(
            "UPDATE deliveries SET trade_count = ? WHERE delivery_id = 'filler'", (trade_count,),
        )

    def _broken_queue_commit(self) -> Any:
        """A context in which the commit to the trade queue fails."""
        return patch.object(
            OwnedTradeQueue, "queue_trades",
            side_effect=sqlite3.OperationalError("ZZ-ERROR-MESSAGE disk is full"),
        )


class TestQueuedNotifierAlone(_DispatchTestCase):
    def test_trades_wait_and_the_fills_are_marked(self) -> None:
        self._notify([self.queued])
        row = self._rows()["q1"]
        self.assertEqual((row["state"], row["trade_count"], row["delivery_id"]), (
            "waiting", 2, self.payload.deliveryId,
        ))
        self.assertEqual(row["keep_until"] - row["queued_at"], 7 * DAY_S)
        self.assertEqual(self.count_rows("trade_queue_parts"), 1)

    def test_notifier_is_not_asked_to_send_anything(self) -> None:
        self._notify([self.queued])
        self.assertEqual(
            (self.queued.prepared, self.queued.write_attempts, self.queued.sent_directly),
            ([], [], []),
        )

    def test_worker_is_woken_after_the_commit(self) -> None:
        def assert_committed() -> None:
            self.assertEqual(self.count_rows("trade_queue_parts"), 1)

        self.wake.side_effect = assert_committed
        self._notify([self.queued])
        self.wake.assert_called_once_with()

    def test_days_come_from_the_notifier(self) -> None:
        self._notify([RecordingQueuedNotifier("q1", keep_unsent_days=30)])
        row = self._rows()["q1"]
        self.assertEqual(row["keep_until"] - row["queued_at"], 30 * DAY_S)

    def test_debug_inbox_is_recorded_with_the_trades(self) -> None:
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "debug/inbox"}):
            self._notify([self.queued])
        self.assertEqual(self._rows()["q1"]["has_debug_override"], 1)

    def test_resend_of_the_same_payload_queues_nothing_more(self) -> None:
        """The process died after the commit and before the mark."""
        self._notify([self.queued])
        self._notify([self.queued])
        self.assertEqual(self.count_rows("deliveries"), 1)
        self.assertEqual(self.count_rows("trade_queue_parts"), 1)

    def test_resend_with_other_fills_queues_only_what_is_new(self) -> None:
        """The other engine sends the same trades with newer ones, under another id."""
        self._notify([self.queued])
        self._notify([self.queued], make_payload(*make_trades(3)))
        counts = sorted(
            row[0] for row in self._query("SELECT trade_count FROM deliveries")
        )
        self.assertEqual(counts, [1, 2])

    def _query(self, sql: str) -> list[tuple[Any, ...]]:
        with connect() as conn:
            return [tuple(row) for row in conn.execute(sql)]

    def test_nothing_of_a_trade_is_logged(self) -> None:
        self._notify([self.queued])
        self.assertTrue(any("2 trade(s) queued" in line for line in self.log_lines))
        self.assert_nothing_of_a_trade_was_said()


class TestQueuedNotifierWithAWebhook(_DispatchTestCase):
    def test_webhook_succeeds(self) -> None:
        self._notify([self.queued, self.webhook])
        self.assertEqual(self._states(), {"w1": "delivered", "q1": "waiting"})
        self.assertEqual(len(self.webhook.sent), 1)

    def test_webhook_is_sent_before_the_trades_are_committed(self) -> None:
        def assert_nothing_queued_yet(_payload: BaseModel) -> None:
            self.assertEqual(self.count_rows("trade_queue_parts"), 0)

        with patch.object(self.webhook, "send", side_effect=assert_nothing_queued_yet):
            self._notify([self.queued, self.webhook])
        self.assertEqual(self.count_rows("trade_queue_parts"), 1)

    def test_webhook_fails_for_now(self) -> None:
        """It has its own retry, on its own schedule, and the fills are marked."""
        self.webhook.errors = [rejected_with(503)]
        self._notify([self.queued, self.webhook])
        rows = self._rows()
        self.assertEqual(self._states(), {"w1": "retrying", "q1": "waiting"})
        self.assertIsNotNone(rows["w1"]["payload"])
        self.assertEqual(rows["w1"]["next_attempt_at"] - rows["w1"]["updated_at"], 60)

    def test_webhook_fails_for_now_with_retries_turned_off(self) -> None:
        self.webhook.errors = [rejected_with(503)]
        with patch.dict(os.environ, {"DELIVERY_RETRY_DELAYS_S": "none"}):
            self._notify([self.queued, self.webhook])
        rows = self._rows()
        self.assertEqual(self._states(), {"w1": "failed", "q1": "waiting"})
        self.assertEqual(rows["w1"]["is_resent_by_engine"], 0)

    def test_webhook_fails_for_good(self) -> None:
        self.webhook.errors = [rejected_with(400)]
        self._notify([self.queued, self.webhook])
        rows = self._rows()
        self.assertEqual(self._states(), {"w1": "failed", "q1": "waiting"})
        self.assertEqual((rows["w1"]["is_resent_by_engine"], rows["w1"]["payload"]), (0, None))
        self.assertEqual(len(self.emails), 1)

    def test_retry_of_the_webhook_that_cannot_be_stored_leaves_the_fills_unmarked(self) -> None:
        """The trades are queued already: the engine's re-send must not queue them again."""
        self.webhook.errors = [rejected_with(503)]
        with patch(
            "relay_core.deliveries.store.OwnedDeliveries.record_send_outcome",
            side_effect=sqlite3.OperationalError("disk is full"),
        ), self.assertRaises(RetryNotQueuedError):
            self._notify([self.queued, self.webhook])
        self._notify([self.queued, self.webhook])
        self.assertEqual(self.count_rows("trade_queue_parts"), 1)
        self.assertEqual(self._states(), {"q1": "waiting", "w1": "delivered"})
        self.assertEqual(len(self.webhook.sent), 2)

    def test_two_queued_notifiers_are_committed_together(self) -> None:
        second = RecordingQueuedNotifier("q2", keep_unsent_days=1)
        self._notify([self.queued, second])
        self.assertEqual(self._states(), {"q1": "waiting", "q2": "waiting"})
        self.wake.assert_called_once_with()


class TestCommitThatFails(_DispatchTestCase):
    def test_alone_nothing_is_marked_and_the_host_is_told(self) -> None:
        with self._broken_queue_commit(), self.assertRaises(TradesNotQueuedError) as raised:
            self._notify([self.queued])
        self.assertEqual(self.count_rows("deliveries"), 0)
        self.assertEqual(self.email_subjects(), ["[relayport] (ibkr) trades could not be queued"])
        self.assertIn("OperationalError", self.emails[0][1])
        self.assertNotIn("ZZ-ERROR-MESSAGE", str(raised.exception))
        self.assert_nothing_of_a_trade_was_said()
        self.wake.assert_not_called()

    def test_engines_send_the_fills_again(self) -> None:
        with self._broken_queue_commit(), self.assertRaises(TradesNotQueuedError) as raised:
            self._notify([self.queued])
        self.assertTrue(is_transient_failure(raised.exception))

    def test_webhook_that_succeeded_is_not_sent_the_resend(self) -> None:
        with self._broken_queue_commit(), self.assertRaises(TradesNotQueuedError):
            self._notify([self.queued, self.webhook])
        self.assertEqual(self._states(), {"w1": "delivered"})
        self._notify([self.queued, self.webhook])
        self.assertEqual(len(self.webhook.sent), 1)
        self.assertEqual(self._states(), {"w1": "delivered", "q1": "waiting"})

    def test_webhook_that_failed_has_no_retry_queued(self) -> None:
        """Nothing is marked, so the engine re-sends: a retry as well would send twice."""
        self.webhook.errors = [rejected_with(503)]
        with self._broken_queue_commit(), self.assertRaises(TradesNotQueuedError):
            self._notify([self.queued, self.webhook])
        row = self._rows()["w1"]
        self.assertEqual((row["state"], row["is_resent_by_engine"], row["payload"]), (
            "failed", 1, None,
        ))

    def test_other_queued_notifier_is_not_committed_either(self) -> None:
        with self._broken_queue_commit(), self.assertRaises(TradesNotQueuedError):
            self._notify([self.queued, RecordingQueuedNotifier("q2")])
        self.assertEqual(self.count_rows("trade_queue_parts"), 0)


class TestSharedConnection(_DispatchTestCase):
    """The recorder, the queue and a direct send of one dispatch use one connection."""

    def _add_failure(self, event: str, condition: str = "1") -> None:
        """Have SQLite refuse the writes that *event* and *condition* describe."""
        with connect() as conn:
            conn.execute(
                f"CREATE TRIGGER fail {event} WHEN {condition}"
                " BEGIN SELECT RAISE(ABORT, 'ZZ-ERROR-MESSAGE'); END"
            )
            conn.commit()

    def test_payload_opens_one(self) -> None:
        zero_days = RecordingQueuedNotifier("q0", keep_unsent_days=0)
        paused = [PausedNotifier(id="p1", name="Paused")]
        cases: dict[str, list[BaseNotifier]] = {
            "webhook": [self.webhook],
            "queue": [self.queued],
            "direct send": [zero_days],
            "all": [self.webhook, self.queued, zero_days],
        }
        for case, notifiers in cases.items():
            with self.subTest(case), record_database_work() as work:
                self._notify(
                    notifiers, make_payload(make_trade(exec_ids=[case])), paused=paused,
                )
                self.assertEqual(work.opened_files, ["deliveries.sqlite"])

    def test_queue_opens_its_own_when_the_recorder_has_none(self) -> None:
        with patch(
            "relay_core.deliveries.recorder.connect",
            side_effect=sqlite3.OperationalError("unable to open"),
        ), record_database_work() as work:
            self._notify([self.queued])
        self.assertEqual(work.opened_files, ["deliveries.sqlite"])
        self.assertEqual(self._states(), {"q1": "waiting"})

    def test_record_that_fails_does_not_spoil_the_commit_to_the_queue(self) -> None:
        for case, event, condition in (
            ("delivered", "AFTER INSERT ON deliveries", "NEW.state = 'delivered'"),
            ("skipped", "AFTER INSERT ON deliveries", "NEW.state = 'skipped'"),
        ):
            with self.subTest(case):
                self._add_failure(event, condition)
                self._notify(
                    [self.webhook, self.queued], make_payload(make_trade(exec_ids=[case])),
                    paused=[PausedNotifier(id="p1", name="Paused")],
                )
                with connect() as conn:
                    conn.execute("DROP TRIGGER fail")
                    states = dict(conn.execute("SELECT notifier_id, state FROM deliveries"))
                    conn.execute("DELETE FROM deliveries")
                    conn.commit()
                expected = {"w1": "delivered", "p1": "skipped", "q1": "waiting"}
                del expected[{"delivered": "w1", "skipped": "p1"}[case]]
                self.assertEqual(states, expected)

    def test_queue_write_that_fails_halfway_is_not_committed_by_the_record_after_it(self) -> None:
        """The failed webhook is recorded after it, on the same connection."""
        self._add_failure("AFTER INSERT ON trade_queue_parts")
        self.webhook.errors = [rejected_with(503)]
        with self.assertRaises(TradesNotQueuedError):
            self._notify([self.webhook, self.queued])
        self.assertEqual(self._states(), {"w1": "failed"})
        for table in ("trade_queue_parts", "trade_queue_seen_trades"):
            self.assertEqual(self.count_rows(table), 0)


class TestQueueThatCannotBeRead(_DispatchTestCase):
    def test_deliveries_db_that_cannot_be_opened(self) -> None:
        with patch(
            "relay_core.deliveries.trade_queue.queueing.connect",
            side_effect=sqlite3.OperationalError("unable to open /a/path"),
        ), self.assertRaises(TradesNotQueuedError) as raised:
            self._notify([self.queued, self.webhook])
        self.assertNotIn("/a/path", str(raised.exception))
        self.assertEqual(len(self.webhook.sent), 1)

    def test_queue_without_a_connection_refuses_every_read_and_write(self) -> None:
        trade_queue = TradeQueueDispatch(None, DispatchedTrades(
            owner_id=OWNER, relay_id=IBKR, delivery_id="d1", broker="ibkr", trades=make_trades(2),
        ))
        to_queue = [NotifierToQueue(notifier_id="q1", notifier_name="x", keep_unsent_days=7)]
        for refused in (
            trade_queue.is_full,
            lambda: trade_queue.find_trades_not_handled("q1"),
            lambda: trade_queue.queue_trades(to_queue, has_debug_override=False),
        ):
            with self.assertRaises(TradesNotQueuedError):
                refused()

    def test_usage_that_cannot_be_read_does_not_mean_there_is_room(self) -> None:
        with patch.object(
            OwnedTradeQueue, "get_usage", side_effect=sqlite3.OperationalError("locked"),
        ), self.assertRaises(TradesNotQueuedError):
            self._notify([self.queued])
        self.assertEqual(self.queued.sent_directly, [])
        self.assertEqual(self.count_rows("trade_queue_parts"), 0)

    def test_direct_send_is_not_made_when_what_was_sent_before_cannot_be_read(self) -> None:
        zero_days = RecordingQueuedNotifier("q0", keep_unsent_days=0)
        with patch.object(
            OwnedTradeQueue, "find_trades_not_handled",
            side_effect=sqlite3.OperationalError("locked"),
        ), self.assertRaises(TradesNotQueuedError):
            self._notify([zero_days])
        self.assertEqual(zero_days.sent_directly, [])


class TestZeroDays(_DispatchTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.zero_days = RecordingQueuedNotifier("q0", keep_unsent_days=0)

    def test_trades_are_sent_directly_and_nothing_of_them_is_stored(self) -> None:
        self._notify([self.zero_days])
        self.assertEqual(self.zero_days.sent_directly, [["ORD1", "ORD2"]])
        row = self._rows()["q0"]
        self.assertEqual((row["state"], row["trade_count"], row["payload"]), ("delivered", 0, None))
        self.assertEqual(self.count_rows("trade_queue_parts"), 0)
        self.wake.assert_not_called()
        self.assertLessEqual(self.zero_days.direct_limits_s[0], DIRECT_SEND_LIMIT_S)
        self.assertGreater(self.zero_days.direct_limits_s[0], DIRECT_SEND_LIMIT_S - 1)

    def test_failure_alone_leaves_the_fills_to_the_engine(self) -> None:
        self.zero_days.direct_errors = [send_failure("refused", "destination")]
        with self.assertRaises(NotificationError) as raised:
            self._notify([self.zero_days])
        row = self._rows()["q0"]
        self.assertEqual((row["state"], row["is_resent_by_engine"]), ("failed", 1))
        self.assertTrue(is_transient_failure(raised.exception))
        self._notify([self.zero_days])
        self.assertEqual(self._states(), {"q0": "delivered"})

    def test_failure_next_to_a_webhook_that_succeeded_is_final(self) -> None:
        self.zero_days.direct_errors = [send_failure("refused", "destination")]
        self._notify([self.zero_days, self.webhook])
        rows = self._rows()
        self.assertEqual(self._states(), {"w1": "delivered", "q0": "failed"})
        self.assertEqual((rows["q0"]["is_resent_by_engine"], rows["q0"]["payload"]), (0, None))
        self.assertEqual(self.count_rows("trade_queue_parts"), 0)
        self.assertEqual(len(self.emails), 1)
        self.assert_nothing_of_a_trade_was_said()

    def test_failure_with_a_webhook_that_failed_too(self) -> None:
        self.zero_days.direct_errors = [send_failure("no_answer", "destination")]
        self.webhook.errors = [not_reached()]
        with self.assertRaises(NotificationError):
            self._notify([self.zero_days, self.webhook])
        rows = self._rows()
        self.assertEqual(self._states(), {"w1": "failed", "q0": "failed"})
        self.assertEqual(
            (rows["w1"]["is_resent_by_engine"], rows["q0"]["is_resent_by_engine"]), (1, 1),
        )

    def test_unexpected_error_of_the_notifier_is_a_failure_of_that_notifier(self) -> None:
        self.zero_days.direct_errors = [RuntimeError("ZZ-ERROR-MESSAGE")]
        self._notify([self.zero_days, self.webhook])
        self.assertEqual(self._rows()["q0"]["last_error"], "RuntimeError")
        self.assert_nothing_of_a_trade_was_said()

    def test_resend_after_the_trades_were_written_does_not_write_them_again(self) -> None:
        """The process died after the direct send and before the mark."""
        self._notify([self.zero_days])
        self._notify([self.zero_days])
        self._notify([self.zero_days], make_payload(*make_trades(3)))
        self.assertEqual(self.zero_days.sent_directly, [["ORD1", "ORD2"], ["ORD3"]])

    def test_resend_of_a_delivery_that_was_sent_directly_is_not_recorded_again(self) -> None:
        self._notify([self.zero_days])
        self._notify([self.zero_days])
        row = self._rows()["q0"]
        self.assertEqual((row["state"], row["attempts"]), ("delivered", 1))

    def test_resend_of_a_delivery_that_was_sent_directly_needs_no_turn(self) -> None:
        """The fills were not marked, and another direct send of the owner goes on."""
        self._notify([self.zero_days])
        with patch("relay_core.notifier.DIRECT_SEND_TURN_WAIT_S", 0.02), \
             OWNER_DIRECT_SENDS.take_turn(OWNER, wait_limit_s=1):
            self._notify([self.zero_days, self.webhook])
            self._notify([self.zero_days])
        rows = self._rows()
        self.assertEqual(self._states(), {"q0": "delivered", "w1": "delivered"})
        self.assertEqual(
            (rows["q0"]["attempts"], rows["q0"]["last_error"], rows["q0"]["is_resent_by_engine"]),
            (1, None, 0),
        )
        self.assertEqual(self.zero_days.sent_directly, [["ORD1", "ORD2"]])
        self.assertEqual(self.emails, [])

    def test_trades_given_before_under_another_delivery_are_recorded_as_delivered(self) -> None:
        """The other engine sends a part of the same trades, under another id."""
        self._notify([self.zero_days])
        again = make_payload(make_trade(1))
        self._notify([self.zero_days], again)
        self.assertEqual(self.zero_days.sent_directly, [["ORD1", "ORD2"]])
        with connect() as conn:
            states = [row[0] for row in conn.execute(
                "SELECT state FROM deliveries WHERE delivery_id = ?", (again.deliveryId,),
            )]
        self.assertEqual(states, ["delivered"])

    def test_next_to_a_notifier_that_keeps_trades(self) -> None:
        self._notify([self.zero_days, self.queued])
        self.assertEqual(self._states(), {"q0": "delivered", "q1": "waiting"})

    def test_one_direct_send_per_owner_at_a_time(self) -> None:
        release = threading.Event()
        is_sending = threading.Event()
        running = {"now": 0, "most": 0}

        class _Slow(RecordingQueuedNotifier):
            def write_part(
                self, prepared: list[QueuedTrade], *, limit_s: float | None = None,
            ) -> None:
                running["now"] += 1
                running["most"] = max(running["most"], running["now"])
                is_sending.set()
                release.wait(5)
                running["now"] -= 1
                super().write_part(prepared, limit_s=limit_s)

        slow = _Slow("q0", keep_unsent_days=0)
        threads = [
            threading.Thread(target=self._notify, args=([slow], make_payload(make_trade(number))))
            for number in (1, 2)
        ]
        for thread in threads:
            thread.start()
        self.assertTrue(is_sending.wait(5))
        threading.Event().wait(0.05)
        release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(running["most"], 1)
        self.assertEqual(len(slow.sent_directly), 2)
        self.assertLess(min(slow.direct_limits_s), DIRECT_SEND_LIMIT_S - 0.04)

    def test_send_that_cannot_get_its_owners_turn_fails_without_sending(self) -> None:
        with patch("relay_core.notifier.DIRECT_SEND_TURN_WAIT_S", 0.02), \
             OWNER_DIRECT_SENDS.take_turn(OWNER, wait_limit_s=1):
            self._notify([self.zero_days, self.webhook])
        self.assertEqual(self.zero_days.sent_directly, [])
        self.assertEqual(
            self._rows()["q0"]["last_error"],
            "Other trades were still being written, so these were not.",
        )

    def test_dispatch_waits_once_for_its_owners_turn_whatever_the_number_of_its_notifiers(
        self,
    ) -> None:
        """Each dispatch that waits holds a thread that polls, listens or serves the console."""
        now = [1000.0]
        waits_s: list[float] = []

        @contextlib.contextmanager
        def turn_that_never_comes(_owner_id: OwnerId, *, wait_limit_s: float) -> Iterator[float]:
            waits_s.append(wait_limit_s)
            now[0] += wait_limit_s
            raise DirectSendTurnNotTakenError("held by another dispatch")
            yield 0.0

        notifiers = [RecordingQueuedNotifier(f"q{n}", keep_unsent_days=0) for n in range(3)]
        with patch("relay_core.notifier.time.monotonic", side_effect=lambda: now[0]), \
             patch.object(OWNER_DIRECT_SENDS, "take_turn", turn_that_never_comes), \
             self.assertRaises(NotificationError):
            self._notify(notifiers)
        self.assertEqual(waits_s, [DIRECT_SEND_TURN_WAIT_S, 0.0, 0.0])
        self.assertEqual([notifier.sent_directly for notifier in notifiers], [[], [], []])

    def test_another_owners_direct_send_does_not_make_this_one_wait(self) -> None:
        with OWNER_DIRECT_SENDS.take_turn(OTHER_OWNER, wait_limit_s=1):
            self._notify([self.zero_days])
        self.assertEqual(self.zero_days.direct_limits_s[0] > DIRECT_SEND_LIMIT_S - 1, True)


class TestFullQueue(_DispatchTestCase):
    def test_new_trades_are_sent_directly_and_not_kept(self) -> None:
        self._fill_queue()
        self._notify([self.queued])
        self.assertEqual(self.queued.sent_directly, [["ORD1", "ORD2"]])
        self.assertEqual(self._rows()["q1"]["state"], "delivered")
        self.assertEqual(self.count_rows("trade_queue_parts"), 1)
        self.assertTrue(any("is full" in line for line in self.log_lines))

    def test_one_trade_below_the_limit_takes_a_whole_payload(self) -> None:
        self._fill_queue(trade_count=MAX_WAITING_TRADES - 1)
        self._notify([self.queued], make_payload(*make_trades(300)))
        self.assertEqual(self._rows()["q1"]["state"], "waiting")
        self.assertEqual(self._rows()["q1"]["trade_count"], 300)
        second = make_payload(*make_trades(2, first=500))
        self._notify([self.queued], second)
        self.assertEqual(self.queued.sent_directly, [["ORD500", "ORD501"]])

    def test_limit_in_bytes(self) -> None:
        self._fill_queue(trade_count=1)
        self.execute("UPDATE deliveries SET stored_bytes = ?", (MAX_WAITING_BYTES,))
        self._notify([self.queued])
        self.assertEqual(self.queued.sent_directly, [["ORD1", "ORD2"]])

    def test_another_owners_full_queue_does_not_count(self) -> None:
        others = RecordingQueuedNotifier("filler", owner_id=OTHER_OWNER)
        self.queue(others, [make_trade(999_999)], delivery_id="filler")
        self.execute("UPDATE deliveries SET trade_count = ?", (MAX_WAITING_TRADES * 2,))
        self._notify([self.queued])
        self.assertEqual(self._rows()["q1"]["state"], "waiting")

    def test_failure_alone_leaves_the_fills_to_the_engine(self) -> None:
        self._fill_queue()
        self.queued.direct_errors = [send_failure("refused", "destination")]
        with self.assertRaises(NotificationError):
            self._notify([self.queued])
        row = self._rows()["q1"]
        self.assertEqual((row["state"], row["is_resent_by_engine"]), ("failed", 1))

    def test_failure_next_to_a_webhook_that_succeeded_is_final(self) -> None:
        self._fill_queue()
        self.queued.direct_errors = [send_failure("refused", "destination")]
        self._notify([self.queued, self.webhook])
        row = self._rows()["q1"]
        self.assertEqual((row["state"], row["is_resent_by_engine"]), ("failed", 0))

    def test_resend_finds_room_again(self) -> None:
        self._fill_queue()
        self.queued.direct_errors = [send_failure("refused", "destination")]
        with self.assertRaises(NotificationError):
            self._notify([self.queued])
        self.execute("DELETE FROM deliveries WHERE delivery_id = 'filler'")
        self._notify([self.queued])
        row = self._rows()["q1"]
        self.assertEqual((row["state"], row["is_resent_by_engine"], row["trade_count"]), (
            "waiting", 0, 2,
        ))


class TestResendOfADeliveryOfTheQueue(_DispatchTestCase):
    """The fills were not marked, and the owner's queue is full when they come again."""

    def setUp(self) -> None:
        super().setUp()
        self.payload = make_payload(*make_trades(3))
        self.stored.save(self.queued)
        # One below the limit: the payload is taken whole, and the queue is then full.
        self._fill_queue(trade_count=MAX_WAITING_TRADES - 1)
        self._notify([self.queued])
        self.key = DeliveryKey(
            relay_id=IBKR, delivery_id=self.payload.deliveryId, notifier_id="q1",
        )

    def _notify_while_another_direct_send_goes_on(
        self, notifiers: Sequence[BaseNotifier],
    ) -> None:
        with patch("relay_core.notifier.DIRECT_SEND_TURN_WAIT_S", 0.02), \
             OWNER_DIRECT_SENDS.take_turn(OWNER, wait_limit_s=1):
            self._notify(notifiers)

    def _write_what_waits(self) -> None:
        # After the moment notify() queued the trades, whatever second it was.
        self.clock.now = time.time() + 1
        self.work_until_idle(self.make_worker())

    def _unreported_loss_count(self) -> int:
        with connect() as conn:
            return OwnedTradeQueue(conn, OWNER).summarise_unreported_losses("q1").delivery_count

    def test_waiting_delivery_stays_waiting_and_is_written_by_the_worker(self) -> None:
        self._notify([self.queued])
        row = self.delivery(self.key)
        self.assertEqual((row["state"], row["trade_count"], row["attempts"]), ("waiting", 3, 0))
        self.assertEqual(len(self.parts(self.key)), 1)
        self.assertEqual(self.queued.sent_directly, [])
        self._write_what_waits()
        self.assertEqual(self.queued.written, [["ORD1", "ORD2", "ORD3"]])
        row = self.delivery(self.key)
        self.assertEqual((row["state"], row["written_trade_count"]), ("delivered", 3))

    def test_waiting_delivery_stays_waiting_when_the_direct_send_gets_no_turn(self) -> None:
        with self.assertRaises(NotificationError):
            self._notify_while_another_direct_send_goes_on([self.queued])
        row = self.delivery(self.key)
        self.assertEqual(
            (row["state"], row["is_resent_by_engine"], row["last_error"]), ("waiting", 0, None),
        )
        self.assertEqual(len(self.parts(self.key)), 1)
        # The engine sends the fills once more, and this time they are marked.
        self._notify([self.queued])
        self.assertEqual(self.delivery(self.key)["state"], "waiting")
        self.assertEqual(self.queued.sent_directly, [])
        self._write_what_waits()
        self.assertEqual(self.queued.written, [["ORD1", "ORD2", "ORD3"]])

    def test_waiting_delivery_stays_waiting_when_no_turn_next_to_a_webhook(self) -> None:
        """The fills are marked then: a ``failed`` row would be the end of the trades."""
        self._notify_while_another_direct_send_goes_on([self.queued, self.webhook])
        self.assertEqual(self.delivery(self.key)["state"], "waiting")
        self._write_what_waits()
        self.assertEqual(self.queued.written, [["ORD1", "ORD2", "ORD3"]])

    def test_delivery_the_queue_gave_up_on_keeps_its_loss_to_report(self) -> None:
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).end_delivery(
                self.key, error="Kept 7 days", reports_loss=True, now=int(time.time()),
            )
        self._fill_queue()
        self._notify([self.queued])
        row = self.delivery(self.key)
        self.assertEqual(
            (row["state"], row["lost_trade_count"], row["last_error"]),
            ("failed", 3, "Kept 7 days"),
        )
        self.assertEqual(self._unreported_loss_count(), 1)
        self.assertEqual(self.queued.sent_directly, [])

    def test_delivery_the_queue_gave_up_on_stays_so_when_the_direct_send_gets_no_turn(self) -> None:
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).end_delivery(
                self.key, error="Kept 7 days", reports_loss=True, now=int(time.time()),
            )
        self._fill_queue()
        with self.assertRaises(NotificationError):
            self._notify_while_another_direct_send_goes_on([self.queued])
        row = self.delivery(self.key)
        self.assertEqual(
            (row["state"], row["is_resent_by_engine"], row["last_error"]),
            ("failed", 0, "Kept 7 days"),
        )
        self.assertEqual(self._unreported_loss_count(), 1)

    def test_delivery_the_worker_wrote_stays_delivered_when_the_direct_send_gets_no_turn(
        self,
    ) -> None:
        self._write_what_waits()
        self._fill_queue()
        self._notify_while_another_direct_send_goes_on([self.queued, self.webhook])
        row = self.delivery(self.key)
        self.assertEqual((row["state"], row["written_trade_count"]), ("delivered", 3))
        self.assertEqual(self.queued.written, [["ORD1", "ORD2", "ORD3"]])


class TestPausedNotifier(_DispatchTestCase):
    def test_new_trades_are_skipped_and_those_waiting_stay(self) -> None:
        self._notify([self.queued], make_payload(make_trade(50)))
        self._notify(
            [self.webhook], paused=[PausedNotifier(id="q1", name="Notifier q1", is_queued=True)],
        )
        with connect() as conn:
            states = sorted(
                row[0] for row in conn.execute("SELECT state FROM deliveries WHERE notifier_id = 'q1'")
            )
        self.assertEqual(states, ["skipped", "waiting"])
        self.assertEqual(self.count_rows("trade_queue_parts"), 1)

    def test_paused_alone_marks_as_for_any_paused_notifier(self) -> None:
        self._notify([], paused=[PausedNotifier(id="q1", name="Notifier q1", is_queued=True)])
        self.assertEqual(self._states(), {"q1": "skipped"})


class TestReplay(_DispatchTestCase):
    def _replay(self, notifiers: Sequence[BaseNotifier]) -> None:
        self._notify(notifiers, send_kind="replay", record_deliveries=False)

    def test_trades_are_queued_again_next_to_the_delivery_they_repeat(self) -> None:
        self._notify([self.queued])
        self._replay([self.queued])
        self._replay([self.queued])
        with connect() as conn:
            rows = conn.execute(
                "SELECT delivery_id, replay_id, state, trade_count FROM deliveries ORDER BY rowid",
            ).fetchall()
        self.assertEqual([row[0] for row in rows], [self.payload.deliveryId] * 3)
        self.assertEqual([(row[2], row[3]) for row in rows], [("waiting", 2)] * 3)
        replay_ids = [row[1] for row in rows]
        self.assertEqual(replay_ids[0], "")
        self.assertEqual(len({*replay_ids}), 3)
        self.assertEqual(self.count_rows("trade_queue_parts"), 3)

    def test_replay_of_a_delivery_that_was_written_is_written_again(self) -> None:
        self.stored.save(self.queued)
        self._notify([self.queued])
        worker = self.make_worker()
        # After the moment notify() queued them, whatever second it was.
        self.clock.now = time.time() + 1
        self.work_until_idle(worker)
        self._replay([self.queued])
        self.clock.now = time.time() + 1
        self.work_until_idle(worker)
        self.assertEqual(self.queued.written, [["ORD1", "ORD2"], ["ORD1", "ORD2"]])

    def test_webhook_is_not_recorded_as_before(self) -> None:
        self._replay([self.queued, self.webhook])
        self.assertEqual(self._states(), {"q1": "waiting"})
        self.assertEqual(len(self.webhook.sent), 1)

    def test_commit_that_fails_is_told_to_the_caller(self) -> None:
        with self._broken_queue_commit(), self.assertRaises(TradesNotQueuedError):
            self._replay([self.queued, self.webhook])

    def test_zero_days_replays_directly_each_time(self) -> None:
        zero_days = RecordingQueuedNotifier("q0", keep_unsent_days=0)
        self._notify([zero_days])
        self._replay([zero_days])
        self._replay([zero_days])
        self.assertEqual(zero_days.sent_directly, [["ORD1", "ORD2"]] * 3)

    def test_replay_does_not_keep_a_later_delivery_from_being_sent_directly(self) -> None:
        zero_days = RecordingQueuedNotifier("q0", keep_unsent_days=0)
        self._replay([zero_days])
        self._notify([zero_days])
        self.assertEqual(zero_days.sent_directly, [["ORD1", "ORD2"]] * 2)

    def test_replay_does_not_keep_a_later_delivery_from_being_queued(self) -> None:
        self._replay([self.queued])
        self._notify([self.queued])
        self.assertEqual(self.count_rows("trade_queue_parts"), 2)

    def test_queued_notifier_needs_to_be_told_what_the_send_is(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "replay or preliminary"):
            self._notify([self.queued], record_deliveries=False)
        self.assertEqual(self.count_rows("deliveries"), 0)


class TestPreliminaryFillsAndErrors(_DispatchTestCase):
    def test_preliminary_send_is_not_given_to_a_queued_notifier(self) -> None:
        zero_days = RecordingQueuedNotifier("q0", keep_unsent_days=0)
        self._notify(
            [self.queued, zero_days, self.webhook], send_kind="preliminary",
            record_deliveries=False,
        )
        self.assertEqual(len(self.webhook.sent), 1)
        self.assertEqual(zero_days.sent_directly, [])
        self.assertEqual(self.count_rows("deliveries"), 0)

    def test_final_fills_after_a_preliminary_send_are_queued_once(self) -> None:
        self._notify([self.queued], send_kind="preliminary", record_deliveries=False)
        self._notify([self.queued])
        self.assertEqual(self.count_rows("trade_queue_parts"), 1)

    def test_payload_with_errors_only_gives_no_row(self) -> None:
        errors_only = make_payload(errors=["Fill skipped: bad timestamp"])
        self._notify(
            [self.queued, self.webhook], errors_only,
            paused=[
                PausedNotifier(id="q2", name="Paused queued", is_queued=True),
                PausedNotifier(id="w2", name="Paused webhook"),
            ],
        )
        self.assertEqual(self._states(), {"w2": "skipped", "w1": "delivered"})
        self.assertEqual(len(self.webhook.sent), 1)

    def test_errors_only_is_not_sent_directly_either(self) -> None:
        zero_days = RecordingQueuedNotifier("q0", keep_unsent_days=0)
        self._notify([zero_days, self.webhook], make_payload(errors=["Fill skipped"]))
        self.assertEqual(zero_days.direct_limits_s, [])
        self.assertEqual(self._states(), {"w1": "delivered"})

    def test_errors_only_with_a_queued_notifier_alone_marks_nothing_and_fails_nothing(self) -> None:
        self._notify([self.queued], make_payload(errors=["Fill skipped"]))
        self.assertEqual(self.count_rows("deliveries"), 0)

    def test_payload_with_trades_and_errors_queues_the_trades_only(self) -> None:
        both = make_payload(*make_trades(2), errors=["ZZ-ERROR-MESSAGE fill skipped"])
        self._notify([self.queued, self.webhook], both)
        self.assertEqual(self._rows()["q1"]["trade_count"], 2)
        with connect() as conn:
            part = OwnedTradeQueue(conn, OWNER).read_part(
                self._key_of("q1"), 0,
            )
        assert part is not None
        self.assertEqual([trade.orderId for trade in part.trades], ["ORD1", "ORD2"])
        for path in self.tmp_dir.iterdir():
            self.assertNotIn(b"fill skipped", path.read_bytes())
        sent = self.webhook.sent[0]
        assert isinstance(sent, WebhookPayloadTrades)
        self.assertEqual(sent.errors, ["ZZ-ERROR-MESSAGE fill skipped"])

    def _key_of(self, notifier_id: str) -> DeliveryKey:
        row = self._rows()[notifier_id]
        return DeliveryKey(
            relay_id=IBKR, delivery_id=row["delivery_id"], notifier_id=notifier_id,
        )


class TestWhatAQueuedNotifierIs(_DispatchTestCase):
    def test_days_out_of_range_are_refused(self) -> None:
        for days in (-1, 31):
            with self.subTest(days=days), self.assertRaises(ValueError):
                RecordingQueuedNotifier("q1", keep_unsent_days=days)
        self.assertEqual(RecordingQueuedNotifier("q1").keep_unsent_days, 7)

    def test_notify_names_no_destination(self) -> None:
        self.assertTrue(issubclass(RecordingQueuedNotifier, QueuedNotifier))
        self.assertFalse(isinstance(self.webhook, QueuedNotifier))

    def test_payload_that_is_not_trades_is_refused(self) -> None:
        class _Other(BaseModel):
            text: str

        with self.assertRaisesRegex(RuntimeError, "cannot be given"):
            self._notify([self.queued], _Other(text="x"))

    def test_notifier_of_another_owner_is_refused_before_anything(self) -> None:
        others = RecordingQueuedNotifier("q9", owner_id=OTHER_OWNER)
        with self.assertRaises(NotifierOwnerMismatchError):
            self._notify([others, self.webhook])
        self.assertEqual(self.webhook.sent, [])
        self.assertEqual(self.count_rows("deliveries"), 0)
