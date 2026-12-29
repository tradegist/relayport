"""The poller and the listener with a queued notifier: what is queued, and what is marked."""

import asyncio
import sqlite3
import unittest
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from relay_core import BrokerRelay, PollerConfig, dedup
from relay_core.context import _reset, init_relays
from relay_core.dedup import get_processed_ids, init_db, mark_with_retries
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.trade_queue.queueing import TradesNotQueuedError
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    IBKR,
    OWNER,
    RecordingQueuedNotifier,
)
from relay_core.listener_engine import _send_and_mark, _send_no_mark
from relay_core.main import _poll_loop
from relay_core.notifier.base import BaseNotifier
from relay_core.poller_engine import poll_once
from relay_core.routes.fake_fill import setup_fake_fill
from shared import BuySell, Fill


def _fill(number: int = 1) -> Fill:
    return Fill(
        source="flex", symbol="AAPL", assetClass="equity", side=BuySell.SELL,
        volume=1.0, price=100.0, cost=100.0, fee=0.0, execId=f"TX{number}",
        orderId=f"ORD{number}", timestamp=f"2025-04-03T10:00:0{number}", raw={},
    )


@pytest.fixture(autouse=True)
def _quiet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from relay_core.fx import _reset_for_tests

    monkeypatch.setenv("FX_RATES_ENABLED", "false")
    monkeypatch.setenv("DELIVERIES_DB_PATH", str(tmp_path / "deliveries.sqlite"))
    monkeypatch.delenv("DEBUG_WEBHOOK_PATH", raising=False)
    monkeypatch.setattr(dedup, "MARK_RETRY_DELAY_S", 0)
    _reset_for_tests()
    with patch("relay_core.notifier.send_alert"), patch("relay_core.notifier.log_payload"), \
         patch("relay_core.deliveries.trade_queue.alerts.send_alert"), \
         patch("relay_core.poller_engine.log_fills"), \
         patch("relay_core.listener_engine.log_fills"):
        yield
    _reset_for_tests()
    _reset()


def _load_relay(notifiers: list[BaseNotifier], fills: list[Fill]) -> BrokerRelay:
    config = PollerConfig(fetch=lambda: "<xml/>", parse=lambda _raw: (list(fills), []), interval=600)
    relay = BrokerRelay(
        id=IBKR, broker="ibkr", name="ibkr", notifiers=list(notifiers), owner_id=OWNER,
        poller_configs=[config], records_deliveries=True,
    )
    _reset()
    init_relays([relay])
    return relay


def _meta_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    return conn


def _waiting_trade_counts() -> list[int]:
    with connect_deliveries_db() as conn:
        return [row[0] for row in conn.execute(
            "SELECT trade_count FROM deliveries WHERE state = 'waiting' ORDER BY rowid",
        )]


def _break_the_queue() -> AbstractContextManager[object]:
    return patch.object(
        OwnedTradeQueue, "queue_trades", side_effect=sqlite3.OperationalError("disk is full"),
    )


class TestPoller:
    def test_trades_are_queued_and_the_fills_marked(self) -> None:
        queued = RecordingQueuedNotifier("q1")
        _load_relay([queued], [_fill(1), _fill(2)])
        dedup_db = init_db(Path(":memory:"))
        poll_once(IBKR, dedup_conn=dedup_db, meta_conn=_meta_db())
        assert _waiting_trade_counts() == [2]
        assert get_processed_ids(dedup_db, {"ibkr:TX1", "ibkr:TX2"}) == {"ibkr:TX1", "ibkr:TX2"}
        assert queued.sent_directly == []

    def test_queue_that_cannot_be_written_leaves_the_fills_unmarked(self) -> None:
        _load_relay([RecordingQueuedNotifier("q1")], [_fill(1)])
        dedup_db, meta_db = init_db(Path(":memory:")), _meta_db()
        with _break_the_queue(), pytest.raises(TradesNotQueuedError):
            poll_once(IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert get_processed_ids(dedup_db, {"ibkr:TX1"}) == set()
        poll_once(IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert _waiting_trade_counts() == [1]
        assert get_processed_ids(dedup_db, {"ibkr:TX1"}) == {"ibkr:TX1"}

    def test_mark_that_fails_once_is_tried_again_and_nothing_is_resent(self) -> None:
        _load_relay([RecordingQueuedNotifier("q1")], [_fill(1)])
        dedup_db = init_db(Path(":memory:"))
        real_mark = dedup.mark_processed_batch
        failures = [sqlite3.OperationalError("database is locked")]

        def fail_once(conn: sqlite3.Connection, exec_ids: list[str]) -> None:
            if failures:
                raise failures.pop()
            real_mark(conn, exec_ids)

        with patch("relay_core.poller_engine.mark_processed_batch", fail_once):
            poll_once(IBKR, dedup_conn=dedup_db, meta_conn=_meta_db())
        assert get_processed_ids(dedup_db, {"ibkr:TX1"}) == {"ibkr:TX1"}

    def test_poll_after_a_mark_that_failed_queues_only_what_is_new(self) -> None:
        """The second poll sends the first fill again, with another under a new id."""
        fills = [_fill(1)]
        _load_relay([RecordingQueuedNotifier("q1")], fills)
        dedup_db, meta_db = init_db(Path(":memory:")), _meta_db()
        with patch(
            "relay_core.poller_engine.mark_processed_batch",
            side_effect=sqlite3.OperationalError("database is locked"),
        ), pytest.raises(sqlite3.OperationalError):
            poll_once(IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        fills.append(_fill(2))
        poll_once(IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert _waiting_trade_counts() == [1, 1]

    def test_replay_queues_the_trades_once_more(self) -> None:
        _load_relay([RecordingQueuedNotifier("q1")], [_fill(1)])
        dedup_db, meta_db = init_db(Path(":memory:")), _meta_db()
        poll_once(IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        poll_once(IBKR, dedup_conn=dedup_db, meta_conn=meta_db, replay=1)
        assert _waiting_trade_counts() == [1, 1]
        with connect_deliveries_db() as conn:
            replay_ids = [row[0] for row in conn.execute("SELECT replay_id FROM deliveries")]
        assert replay_ids[0] == "" and len(replay_ids[1]) == 32


class TestListener:
    def test_trades_are_queued_and_the_fills_marked(self, tmp_path: Path) -> None:
        _load_relay([RecordingQueuedNotifier("q1")], [])
        db_path = str(tmp_path / "dedup.db")
        _send_and_mark(IBKR, [_fill(1)], db_path)
        assert _waiting_trade_counts() == [1]
        conn = init_db(Path(db_path))
        try:
            assert get_processed_ids(conn, {"ibkr:TX1"}) == {"ibkr:TX1"}
        finally:
            conn.close()

    def test_queue_that_cannot_be_written_leaves_the_fills_unmarked(self, tmp_path: Path) -> None:
        _load_relay([RecordingQueuedNotifier("q1")], [])
        db_path = str(tmp_path / "dedup.db")
        with _break_the_queue(), pytest.raises(TradesNotQueuedError):
            _send_and_mark(IBKR, [_fill(1)], db_path)
        conn = init_db(Path(db_path))
        try:
            assert get_processed_ids(conn, {"ibkr:TX1"}) == set()
        finally:
            conn.close()

    def test_poller_after_a_listener_that_died_before_its_mark_queues_nothing_twice(
        self, tmp_path: Path,
    ) -> None:
        """The listener queued one order; the poller then sends it with another one."""
        _load_relay([RecordingQueuedNotifier("q1")], [_fill(1), _fill(2)])
        with patch(
            "relay_core.listener_engine.mark_processed_batch_with_orders",
            side_effect=sqlite3.OperationalError("database is locked"),
        ), pytest.raises(sqlite3.OperationalError):
            _send_and_mark(IBKR, [_fill(1)], str(tmp_path / "dedup.db"))
        poll_once(IBKR, dedup_conn=init_db(Path(":memory:")), meta_conn=_meta_db())
        assert _waiting_trade_counts() == [1, 1]

    def test_preliminary_fills_are_not_queued(self) -> None:
        queued = RecordingQueuedNotifier("q1")
        zero_days = RecordingQueuedNotifier("q0", keep_unsent_days=0)
        _load_relay([queued, zero_days], [])
        _send_no_mark(IBKR, [_fill(1)])
        assert _waiting_trade_counts() == []
        assert zero_days.sent_directly == []

    def test_final_fills_after_the_preliminary_ones_are_queued(self, tmp_path: Path) -> None:
        _load_relay([RecordingQueuedNotifier("q1")], [])
        _send_no_mark(IBKR, [_fill(1)])
        _send_and_mark(IBKR, [_fill(1)], str(tmp_path / "dedup.db"))
        assert _waiting_trade_counts() == [1]


class TestMarkWithRetries:
    def test_gives_up_after_three_attempts(self) -> None:
        conn = init_db(Path(":memory:"))
        attempts: list[int] = []

        def mark() -> None:
            attempts.append(1)
            conn.execute("INSERT OR IGNORE INTO processed_fills (exec_id) VALUES ('half')")
            raise sqlite3.OperationalError("database is locked")

        with pytest.raises(sqlite3.OperationalError):
            mark_with_retries(conn, mark)
        assert len(attempts) == dedup.MARK_ATTEMPTS == 3
        assert not conn.in_transaction
        assert get_processed_ids(conn, {"half"}) == set()

    def test_other_errors_are_not_tried_again(self) -> None:
        conn = init_db(Path(":memory:"))
        attempts: list[int] = []

        def mark() -> None:
            attempts.append(1)
            raise ValueError("a bug")

        with pytest.raises(ValueError, match="a bug"):
            mark_with_retries(conn, mark)
        assert len(attempts) == 1

    def test_attempt_that_failed_halfway_leaves_no_open_transaction(self) -> None:
        conn = init_db(Path(":memory:"))
        failures = [sqlite3.OperationalError("database is locked")]

        def mark() -> None:
            conn.execute("INSERT OR IGNORE INTO processed_fills (exec_id) VALUES ('half')")
            if failures:
                raise failures.pop()
            dedup.mark_processed_batch(conn, ["whole"])

        mark_with_retries(conn, mark)
        assert not conn.in_transaction
        assert get_processed_ids(conn, {"half", "whole"}) == {"half", "whole"}


class TestPollLoop(unittest.IsolatedAsyncioTestCase):
    async def test_queue_that_cannot_be_written_is_not_an_outage_of_the_broker(self) -> None:
        relay = _load_relay([RecordingQueuedNotifier("q1")], [_fill(1)])
        relay.poll_locks = [asyncio.Lock()]
        with patch(
            "relay_core.main.poll_once", side_effect=TradesNotQueuedError("not queued"),
        ), patch("relay_core.main.OutageTracker") as tracker, \
             patch("relay_core.main.asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError)):
            tracker.return_value.record_success.return_value = None
            with self.assertRaises(asyncio.CancelledError):
                await _poll_loop(relay, 0)
        tracker.return_value.record_success.assert_called_once_with()
        tracker.return_value.record_failure.assert_not_called()


class TestFakeFillRoute(unittest.IsolatedAsyncioTestCase):
    async def test_queue_that_cannot_be_written_is_reported_and_nothing_is_marked(self) -> None:
        relay = _load_relay([RecordingQueuedNotifier("q1")], [])
        app = web.Application()
        setup_fake_fill(app, {relay.id: relay})
        async with TestClient(TestServer(app)) as client:
            with patch(
                "relay_core.routes.fake_fill.send_made_up_fills_and_mark",
                side_effect=TradesNotQueuedError("Delivery d1: cannot write the trade queue"),
            ):
                response = await client.post(
                    f"/relays/{relay.id}/fake-fill", json={"side": "buy"},
                )
            body = await response.json()
        self.assertEqual(response.status, 500)
        self.assertIn("trade queue", body["error"])
        self.assertIn("NOT marked", body["error"])
        self.assertNotIn("Delivery d1", body["error"])
