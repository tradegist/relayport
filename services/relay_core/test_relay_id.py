"""Unit tests for relay ids — what a relay's keys are built from.

Two guarantees:

* A relay defined in env has its env name as id, so its keys are
  ``ibkr:…``. Deployed dedup and metadata databases hold those keys: a
  different key would make the relay send its trades again.
* Keys are built from the id and never from the broker, so two relays on
  the same broker share nothing. The payload names both: ``broker`` and
  ``relayId``. A stored latest trade names the id.
"""

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from relay_core import BrokerRelay, PollerConfig
from relay_core.context import _reset, get_relay, init_relays
from relay_core.dedup import (
    _book_trade_row_id,
    get_processed_ids,
    init_db,
    mark_processed_batch_with_orders,
)
from relay_core.deliveries import latest_trade_recorder
from relay_core.deliveries.latest_trades import OwnedLatestTrades
from relay_core.deliveries.store import connect
from relay_core.health import OutageTracker
from relay_core.inflight import INFLIGHT_ORDERS
from relay_core.listener_engine import _send_and_mark, _send_no_mark
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.owner_id import OwnerId
from relay_core.poller_engine import (
    _meta_key,
    _prefix_ids,
    poll_once,
    set_bridge_cursor,
    set_last_poll_ts,
)
from relay_core.relay_id import RelayId, env_relay_id
from shared import BuySell, Fill, to_epoch

# The relay that env defines as RELAYS=ibkr, and a second relay on the same
# broker with an id of its own, as relays stored in the console db will have.
_ENV_RELAY = RelayId("ibkr")
_SECOND_RELAY = RelayId("3f9c2a7d")
_OWNER = OwnerId("a" * 32)


def _fill(exec_id: str = "TX1", order_id: str = "ORD1") -> Fill:
    return Fill(
        source="flex", symbol="AAPL", assetClass="equity", side=BuySell.BUY,
        volume=1.0, price=100.0, cost=100.0, fee=0.0,
        execId=exec_id, orderId=order_id, timestamp="2025-04-03T10:00:00", raw={},
    )


@pytest.fixture(autouse=True)
def _disable_fx(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from relay_core.fx import _reset_for_tests

    monkeypatch.setenv("FX_RATES_ENABLED", "false")
    _reset_for_tests()
    yield
    _reset_for_tests()


@pytest.fixture()
def two_relays_on_one_broker() -> None:
    """Both relays poll the same fill, as two relays on one broker account would."""
    config = PollerConfig(fetch=lambda: "<xml/>", parse=lambda _raw: ([_fill()], []), interval=600)
    _reset()
    init_relays([
        BrokerRelay(
            id=_ENV_RELAY, broker="ibkr", name="ibkr", notifiers=[], poller_configs=[config],
        ),
        BrokerRelay(
            id=_SECOND_RELAY, broker="ibkr", name="Second account", notifiers=[],
            poller_configs=[config],
        ),
    ])


@pytest.fixture()
def deliveries_db_path(
    two_relays_on_one_broker: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    """Both relays record their deliveries, as with the web console on."""
    db_path = str(tmp_path / "deliveries.sqlite")
    # As the start does, before anything is sent: two threads that both
    # make the file can find it locked.
    with connect(db_path):
        pass
    monkeypatch.setenv("DELIVERIES_DB_PATH", db_path)
    for relay_id in (_ENV_RELAY, _SECOND_RELAY):
        relay = get_relay(relay_id)
        relay.owner_id = _OWNER
        relay.records_deliveries = True
    latest_trade_recorder.start_latest_trade_recorder()
    with patch("relay_core.notifier.log_payload"):
        yield db_path
    latest_trade_recorder._reset()


def _relays_of_latest_trades(deliveries_db_path: str) -> list[RelayId]:
    """The relay each stored latest trade names, once everything handed over is recorded."""
    latest_trade_recorder._reset()
    with connect(deliveries_db_path) as conn:
        latest_trades = OwnedLatestTrades(conn, _OWNER).list_latest_trades()
    return sorted(latest.relay_id for latest in latest_trades)


@pytest.fixture()
def dedup_db() -> sqlite3.Connection:
    return init_db(Path(":memory:"))


@pytest.fixture()
def meta_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    return conn


def _keys(conn: sqlite3.Connection, table: str, column: str) -> set[str]:
    return {row[0] for row in conn.execute(f"SELECT {column} FROM {table}")}


class TestKeysOfAnEnvRelay:
    """The literal keys deployed databases hold. A different key re-sends trades."""

    def test_env_relay_id_is_the_env_name(self) -> None:
        assert env_relay_id("ibkr") == "ibkr"
        assert env_relay_id("kraken") == "kraken"

    def test_dedup_keys(self) -> None:
        assert _prefix_ids(_ENV_RELAY, ["TX1"]) == ["ibkr:TX1"]
        assert _book_trade_row_id(_ENV_RELAY, "poll", "KEY") == "ibkr:bt:poll:KEY"
        assert _book_trade_row_id(_ENV_RELAY, "ws", "KEY") == "ibkr:bt:ws:KEY"

    def test_watermark_keys(self, meta_db: sqlite3.Connection) -> None:
        assert _meta_key(_ENV_RELAY, 0) == "ibkr:last_poll_ts"
        assert _meta_key(_ENV_RELAY, 1) == "ibkr:1:last_poll_ts"
        set_last_poll_ts(meta_db, 1_700_000_000, _ENV_RELAY)
        set_last_poll_ts(meta_db, 1_700_000_000, _ENV_RELAY, 1)
        assert _keys(meta_db, "metadata", "key") == {"ibkr:last_poll_ts", "ibkr:1:last_poll_ts"}

    def test_bridge_cursor_keys(self, meta_db: sqlite3.Connection) -> None:
        set_bridge_cursor(meta_db, _ENV_RELAY, 42, "bridge-a")
        assert _keys(meta_db, "metadata", "key") == {"ibkr:bridge_last_seq", "ibkr:bridge_id"}

    def test_alert_cooldown_key(self) -> None:
        assert OutageTracker(_ENV_RELAY, "poller", 900)._key == "outage:ibkr:poller"


@pytest.mark.usefixtures("two_relays_on_one_broker")
class TestKeysAreBuiltFromTheIdNotTheBroker:
    @patch("relay_core.poller_engine.notify")
    def test_poller_marks_and_watermarks_under_the_id(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        poll_once(_SECOND_RELAY, dedup_conn=dedup_db, meta_conn=meta_db)

        assert _keys(dedup_db, "processed_fills", "exec_id") == {"3f9c2a7d:TX1"}
        assert _keys(meta_db, "metadata", "key") == {"3f9c2a7d:last_poll_ts"}

    @patch("relay_core.poller_engine.notify")
    def test_poller_payload_carries_the_broker_and_the_id(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        poll_once(_SECOND_RELAY, dedup_conn=dedup_db, meta_conn=meta_db)

        payload = mock_notify.call_args.args[1]
        assert isinstance(payload, WebhookPayloadTrades)
        assert payload.broker == "ibkr"
        assert payload.relayId == "3f9c2a7d"
        assert mock_notify.call_args.kwargs["relay_id"] == _SECOND_RELAY

    @patch("relay_core.poller_engine.notify")
    def test_poller_replay_payload_carries_the_broker_and_the_id(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """A replay re-sends fills that are already processed."""
        poll_once(_SECOND_RELAY, dedup_conn=dedup_db, meta_conn=meta_db)
        mock_notify.reset_mock()

        poll_once(_SECOND_RELAY, dedup_conn=dedup_db, meta_conn=meta_db, replay=1)

        payload = mock_notify.call_args.args[1]
        assert (payload.broker, payload.relayId) == ("ibkr", "3f9c2a7d")

    @patch("relay_core.poller_engine.notify")
    def test_timestamp_warning_names_the_brokers_env_variable(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Listener times are looked up under the id; env variables are per broker."""
        mark_processed_batch_with_orders(
            dedup_db, [("3f9c2a7d:TX1", "ORD1")],
            {"3f9c2a7d:TX1": to_epoch("2025-04-03T14:00:00")},
        )
        with caplog.at_level("WARNING", logger="poller.3f9c2a7d"):
            poll_once(_SECOND_RELAY, dedup_conn=dedup_db, meta_conn=meta_db)

        assert "Timestamp mismatch: 1 of 1 fill(s)" in caplog.text
        assert "check IBKR_ACCOUNT_TIMEZONE" in caplog.text

    @patch("relay_core.poller_engine.notify")
    def test_two_relays_on_one_broker_each_send_the_same_fill(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """Dedup is per relay: one relay's processed fill is new to the other."""
        assert len(poll_once(_SECOND_RELAY, dedup_conn=dedup_db, meta_conn=meta_db)) == 1
        assert len(poll_once(_ENV_RELAY, dedup_conn=dedup_db, meta_conn=meta_db)) == 1
        assert mock_notify.call_count == 2
        # Each one then sees its own fill as processed.
        assert poll_once(_SECOND_RELAY, dedup_conn=dedup_db, meta_conn=meta_db) == []
        assert poll_once(_ENV_RELAY, dedup_conn=dedup_db, meta_conn=meta_db) == []
        assert mock_notify.call_count == 2
        assert get_processed_ids(dedup_db, {"ibkr:TX1", "3f9c2a7d:TX1"}) == {
            "ibkr:TX1", "3f9c2a7d:TX1",
        }

    @patch("relay_core.listener_engine.notify")
    def test_listener_marks_under_the_id_and_sends_the_broker_and_the_id(
        self, mock_notify: MagicMock, tmp_path: Any,
    ) -> None:
        db_path = str(tmp_path / "dedup.db")
        _send_and_mark(_SECOND_RELAY, [_fill()], db_path)

        conn = init_db(Path(db_path))
        try:
            assert _keys(conn, "processed_fills", "exec_id") == {"3f9c2a7d:TX1"}
        finally:
            conn.close()
        payload = mock_notify.call_args.args[1]
        assert payload.broker == "ibkr"
        assert payload.relayId == "3f9c2a7d"
        assert mock_notify.call_args.kwargs["relay_id"] == _SECOND_RELAY

    @patch("relay_core.listener_engine.notify")
    def test_listener_preliminary_payload_carries_the_broker_and_the_id(
        self, mock_notify: MagicMock,
    ) -> None:
        _send_no_mark(_SECOND_RELAY, [_fill()])

        payload = mock_notify.call_args.args[1]
        assert (payload.broker, payload.relayId) == ("ibkr", "3f9c2a7d")

    @patch("relay_core.listener_engine.notify")
    def test_listener_fill_of_one_relay_is_new_to_the_other(
        self, mock_notify: MagicMock, tmp_path: Any,
    ) -> None:
        db_path = str(tmp_path / "dedup.db")
        _send_and_mark(_SECOND_RELAY, [_fill()], db_path)
        _send_and_mark(_ENV_RELAY, [_fill()], db_path)
        _send_and_mark(_ENV_RELAY, [_fill()], db_path)  # the env relay's own repeat is dropped
        assert mock_notify.call_count == 2

    def test_poller_keeps_the_latest_trade_of_each_relay_under_its_id(
        self, deliveries_db_path: str,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        poll_once(_SECOND_RELAY, dedup_conn=dedup_db, meta_conn=meta_db)
        poll_once(_ENV_RELAY, dedup_conn=dedup_db, meta_conn=meta_db)

        assert _relays_of_latest_trades(deliveries_db_path) == ["3f9c2a7d", "ibkr"]

    def test_listener_keeps_the_latest_trade_of_each_relay_under_its_id(
        self, deliveries_db_path: str, tmp_path: Path,
    ) -> None:
        dedup_db_path = str(tmp_path / "dedup.db")
        _send_and_mark(_SECOND_RELAY, [_fill()], dedup_db_path)
        _send_and_mark(_ENV_RELAY, [_fill()], dedup_db_path)

        assert _relays_of_latest_trades(deliveries_db_path) == ["3f9c2a7d", "ibkr"]

    def test_in_flight_orders_are_per_relay(self) -> None:
        INFLIGHT_ORDERS.register(_SECOND_RELAY, ["ORD1"])
        try:
            assert INFLIGHT_ORDERS.intersect(_SECOND_RELAY, ["ORD1"]) == {"ORD1"}
            assert INFLIGHT_ORDERS.intersect(_ENV_RELAY, ["ORD1"]) == set()
        finally:
            INFLIGHT_ORDERS.release(_SECOND_RELAY, ["ORD1"])

    def test_alert_cooldowns_are_per_relay(self) -> None:
        assert OutageTracker(_SECOND_RELAY, "poller", 900)._key == "outage:3f9c2a7d:poller"

    def test_the_relay_context_is_keyed_by_id(self) -> None:
        assert get_relay(_SECOND_RELAY).name == "Second account"
        assert get_relay(_ENV_RELAY).broker == get_relay(_SECOND_RELAY).broker == "ibkr"
        with pytest.raises(KeyError):
            get_relay(RelayId("Second account"))
