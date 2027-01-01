"""Unit tests for the thread that keeps the latest trades."""

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import DEFAULT, patch

from relay_core.deliveries import latest_trade_recorder
from relay_core.deliveries.latest_trade_recorder import (
    LatestTradeRecorder,
    _SentTrades,
    hand_over_latest_trades,
    select_latest_per_source,
    start_latest_trade_recorder,
)
from relay_core.deliveries.latest_trades import MAX_TRADE_BYTES, LatestTrade, OwnedLatestTrades
from relay_core.deliveries.store import connect, init_db
from relay_core.deliveries.trade_queue.test_support import record_database_work
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import BuySell, Source, Trade

_IBKR = RelayId("ibkr")
_OWNER = OwnerId("a" * 32)
_ACCOUNT = "UXXXXXXX"
_LOGGER = "deliveries.latest_trades"

# 2026-01-02T10:00:00 UTC.
_TEN = 1767348000


def _trade(
    order_id: str = "ORD1", timestamp: str = "2026-01-02T10:00:00", *, source: Source = "flex",
    **raw: Any,
) -> Trade:
    return Trade(
        source=source, symbol="AAPL", assetClass="equity", side=BuySell.BUY,
        volume=1, price=100, cost=100, fee=0, orderId=order_id,
        timestamp=timestamp, execIds=["TX1"], fillCount=1, raw={"accountId": _ACCOUNT, **raw},
    )


class TestSentTrades(unittest.TestCase):
    def test_repr_holds_nothing_of_the_trades(self) -> None:
        self.assertNotIn(_ACCOUNT, repr(_SentTrades(_OWNER, _IBKR, "real", [_trade()])))


class TestSelectLatestPerSource(unittest.TestCase):
    def _selected(self, *trades: Trade, now: int = _TEN + 3600) -> dict[str, tuple[int, str]]:
        return {
            source: (executed_at, trade.orderId)
            for source, (executed_at, trade) in select_latest_per_source(trades, now).items()
        }

    def test_newest_of_each_source_whatever_the_order(self) -> None:
        self.assertEqual(
            self._selected(
                _trade("new"), _trade("old", "2026-01-02T09:00:00"),
                _trade("other", "2026-01-02T08:00:00", source="commissionReportEvent"),
            ),
            {"flex": (_TEN, "new"), "commissionReportEvent": (_TEN - 7200, "other")},
        )

    def test_last_of_two_at_the_same_time(self) -> None:
        self.assertEqual(self._selected(_trade("one"), _trade("two")), {"flex": (_TEN, "two")})

    def test_time_that_is_missing_or_unreadable_is_the_oldest(self) -> None:
        for timestamp in ("", "2026-01-02T10:00:00Z", "yesterday"):
            with self.subTest(timestamp):
                self.assertEqual(self._selected(_trade("a", timestamp)), {"flex": (0, "a")})
                self.assertEqual(
                    self._selected(_trade("dated"), _trade("a", timestamp)),
                    {"flex": (_TEN, "dated")},
                )

    def test_time_in_the_future_is_now(self) -> None:
        self.assertEqual(self._selected(_trade("a"), now=_TEN - 60), {"flex": (_TEN - 60, "a")})


class _RecorderTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "deliveries.sqlite")
        env_patcher = patch.dict(os.environ, {"DELIVERIES_DB_PATH": self.db_path})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def _hand_over(self, recorder: LatestTradeRecorder, *trades: Trade) -> None:
        recorder.hand_over(trades, owner_id=_OWNER, relay_id=_IBKR, kind="real")

    def _stored(self) -> list[LatestTrade]:
        with connect(self.db_path) as conn:
            return OwnedLatestTrades(conn, _OWNER).list_latest_trades()


class TestLatestTradeRecorder(_RecorderTestCase):
    def test_trades_are_recorded_in_the_order_they_came(self) -> None:
        recorder = LatestTradeRecorder()
        self._hand_over(recorder, _trade("one"))
        self._hand_over(recorder, _trade("two"))
        recorder.close()
        [latest] = self._stored()
        self.assertEqual((latest.trade.orderId, latest.executed_at), ("two", _TEN))

    def test_kind_is_stored(self) -> None:
        recorder = LatestTradeRecorder()
        recorder.hand_over([_trade()], owner_id=_OWNER, relay_id=_IBKR, kind="made_up")
        recorder.close()
        self.assertTrue(self._stored()[0].is_made_up)

    def test_payload_without_trades_opens_nothing(self) -> None:
        recorder = LatestTradeRecorder()
        self._hand_over(recorder)
        recorder.close()
        self.assertFalse(Path(self.db_path).exists())

    def test_oversized_trade_does_not_stop_that_of_another_source(self) -> None:
        recorder = LatestTradeRecorder()
        with self.assertLogs(_LOGGER, level="WARNING") as logs:
            self._hand_over(
                recorder, _trade("large", text="x" * MAX_TRADE_BYTES),
                _trade("small", source="commissionReportEvent"),
            )
            recorder.close()
        self.assertEqual([latest.trade.orderId for latest in self._stored()], ["small"])
        self.assertEqual(
            logs.output,
            [f"WARNING:{_LOGGER}:[ibkr] The latest trade was not kept (TradeTooLargeError)"],
        )

    def test_failure_is_logged_without_the_trade_and_the_next_one_is_recorded(self) -> None:
        with patch(
            "relay_core.deliveries.latest_trade_recorder.init_db",
            side_effect=[sqlite3.OperationalError(f"near {_ACCOUNT}"), DEFAULT], wraps=init_db,
        ), self.assertLogs(_LOGGER, level="DEBUG") as logs:
            recorder = LatestTradeRecorder()
            self._hand_over(recorder, _trade("lost"))
            self._hand_over(recorder, _trade("kept"))
            recorder.close()
        self.assertEqual([latest.trade.orderId for latest in self._stored()], ["kept"])
        self.assertEqual(
            logs.output,
            [f"WARNING:{_LOGGER}:[ibkr] The latest trade was not kept (OperationalError)"],
        )
        self.assertIsNone(logs.records[0].exc_info)

    def test_every_payload_uses_the_connection_of_the_first(self) -> None:
        recorder = LatestTradeRecorder()
        with record_database_work() as work:
            for number in range(5):
                self._hand_over(
                    recorder, _trade(f"flex{number}"),
                    _trade(f"event{number}", source="commissionReportEvent"),
                )
            recorder.close()
        self.assertEqual(work.opened_files, ["deliveries.sqlite"])
        self.assertEqual(
            {latest.trade.orderId for latest in self._stored()}, {"flex4", "event4"},
        )

    def test_trade_after_a_failed_write_is_recorded_on_a_new_connection(self) -> None:
        with connect(self.db_path) as conn:
            conn.execute(
                "CREATE TRIGGER fail BEFORE INSERT ON latest_trades WHEN NEW.source = 'flex'"
                " BEGIN SELECT RAISE(ABORT, 'ZZ-ERROR-MESSAGE'); END"
            )
            conn.commit()
        recorder = LatestTradeRecorder()
        with record_database_work() as work, \
             self.assertLogs(_LOGGER, level="WARNING") as logs:
            self._hand_over(recorder, _trade("lost"))
            self._hand_over(recorder, _trade("kept", source="commissionReportEvent"))
            recorder.close()
        self.assertEqual(work.count_opened("deliveries.sqlite"), 2)
        self.assertEqual([latest.trade.orderId for latest in self._stored()], ["kept"])
        self.assertEqual(
            logs.output,
            [f"WARNING:{_LOGGER}:[ibkr] The latest trade was not kept (IntegrityError)"],
        )

    def test_connection_holds_no_lock_between_two_payloads(self) -> None:
        # The file exists already: two connections that create it at once can collide.
        self.assertEqual(self._stored(), [])
        recorder = LatestTradeRecorder()
        self.addCleanup(recorder.close)
        self._hand_over(recorder, _trade("one"))
        deadline = time.monotonic() + 5
        while not self._stored():
            self.assertLess(time.monotonic(), deadline)
        with connect(self.db_path) as conn:
            is_busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        self.assertEqual(is_busy, 0)

    def test_full_queue_neither_waits_nor_raises(self) -> None:
        is_recording, may_go_on = threading.Event(), threading.Event()

        def open_when_allowed(*_: object) -> None:
            is_recording.set()
            may_go_on.wait(5)
            raise sqlite3.OperationalError("locked")

        with patch(
            "relay_core.deliveries.latest_trade_recorder.init_db", open_when_allowed,
        ), self.assertLogs(_LOGGER, level="WARNING") as logs:
            recorder = LatestTradeRecorder(max_waiting=1)
            self._hand_over(recorder, _trade())
            self.assertTrue(is_recording.wait(5))
            self._hand_over(recorder, _trade())
            # One is being recorded and one waits: there is no place for this one.
            self._hand_over(recorder, _trade())
            self.assertFalse(may_go_on.is_set())
            self.assertEqual(
                logs.output, [f"WARNING:{_LOGGER}:[ibkr] The latest trade was not kept (Full)"],
            )
            may_go_on.set()
            recorder.close()


class TestRecorderOfTheProcess(_RecorderTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(latest_trade_recorder._reset)

    def test_nothing_is_kept_until_it_is_started(self) -> None:
        hand_over_latest_trades([_trade()], owner_id=_OWNER, relay_id=_IBKR, kind="real")
        self.assertFalse(Path(self.db_path).exists())
        start_latest_trade_recorder()
        hand_over_latest_trades([_trade()], owner_id=_OWNER, relay_id=_IBKR, kind="real")
        latest_trade_recorder._reset()
        self.assertEqual(len(self._stored()), 1)

    def test_starts_once(self) -> None:
        start_latest_trade_recorder()
        with self.assertRaises(RuntimeError):
            start_latest_trade_recorder()


if __name__ == "__main__":
    unittest.main()
