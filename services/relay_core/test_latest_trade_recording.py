"""Which sends have their latest trade kept, from the engines down to the file.

The rules of the store and of the recorder's thread have their own tests in
``deliveries/``. Here the engines and ``notify()`` run for real.
"""

import logging
import sqlite3
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from relay_core import BrokerRelay, PollerConfig
from relay_core.context import _reset as reset_relays
from relay_core.context import init_relays
from relay_core.dedup import get_processed_ids, init_db
from relay_core.deliveries import latest_trade_recorder
from relay_core.deliveries.latest_trades import MAX_TRADE_BYTES, LatestTrade, OwnedLatestTrades
from relay_core.deliveries.store import connect
from relay_core.listener_engine import (
    _send_and_mark,
    _send_no_mark,
    send_made_up_fills_and_mark,
)
from relay_core.notifier import NotificationError, NotifierOwnerMismatchError, notify
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.test_support import rejected_with
from relay_core.owner_id import OwnerId
from relay_core.poller_engine import poll_once
from relay_core.relay_id import RelayId
from shared import BuySell, Fill

_IBKR = RelayId("ibkr")
_OWNER, _OTHER_OWNER = OwnerId("a" * 32), OwnerId("b" * 32)
_ACCOUNT = "UXXXXXXX"


def _fill(exec_id: str = "TX1", order_id: str = "ORD1", **raw: object) -> Fill:
    return Fill(
        source="flex", symbol="AAPL", assetClass="equity", side=BuySell.BUY,
        volume=1, price=100, cost=100, fee=0, execId=exec_id, orderId=order_id,
        timestamp="2026-01-02T10:00:00", raw={"accountId": _ACCOUNT, **raw},
    )


def _notifier(error: Exception | None = None, owner_id: OwnerId | None = _OWNER) -> MagicMock:
    notifier = MagicMock()
    notifier.owner_id = owner_id
    notifier.instance_label = "n1"
    notifier.display_name = "Prod hook"
    notifier.send.side_effect = error
    return notifier


class _Deployment:
    """One relay of one owner, with real files."""

    def __init__(self, directory: Path) -> None:
        self.deliveries_db_path = directory / "deliveries.sqlite"
        # As the start does, before anything is sent: two threads that both
        # make the file can find it locked.
        with connect(str(self.deliveries_db_path)):
            pass
        self.dedup_db_path = str(directory / "dedup.db")
        self.fills = [_fill()]
        self.meta_db = sqlite3.connect(":memory:")
        self.meta_db.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
        self.relay = BrokerRelay(
            id=_IBKR, broker="ibkr", name="ibkr", notifiers=[_notifier()], owner_id=_OWNER,
            records_deliveries=True,
            poller_configs=[PollerConfig(
                fetch=lambda: "<xml/>", parse=lambda _raw: (list(self.fills), []), interval=600,
            )],
        )
        reset_relays()
        init_relays([self.relay])

    def poll(self, *, replay: int = 0) -> None:
        dedup_db = init_db(Path(self.dedup_db_path))
        try:
            poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=self.meta_db, replay=replay)
        finally:
            dedup_db.close()

    def is_marked(self, exec_id: str = "TX1") -> bool:
        conn = init_db(Path(self.dedup_db_path))
        try:
            return bool(get_processed_ids(conn, {f"ibkr:{exec_id}"}))
        finally:
            conn.close()

    def kept(self) -> list[LatestTrade]:
        """What is stored once everything handed over was dealt with."""
        latest_trade_recorder._reset()
        with connect(str(self.deliveries_db_path)) as conn:
            return OwnedLatestTrades(conn, _OWNER).list_latest_trades()

    def kept_order_ids(self) -> list[str]:
        return [latest.trade.orderId for latest in self.kept()]


@pytest.fixture
def deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Deployment]:
    from relay_core.fx import _reset_for_tests

    monkeypatch.setenv("FX_RATES_ENABLED", "false")
    monkeypatch.delenv("DEBUG_WEBHOOK_PATH", raising=False)
    monkeypatch.delenv("DELIVERY_RETRY_DELAYS_S", raising=False)
    _reset_for_tests()
    with tempfile.TemporaryDirectory() as directory, \
         patch("relay_core.notifier.send_alert"), patch("relay_core.notifier.log_payload"), \
         patch("relay_core.poller_engine.log_fills"), \
         patch("relay_core.listener_engine.log_fills"):
        deployment = _Deployment(Path(directory))
        monkeypatch.setenv("DELIVERIES_DB_PATH", str(deployment.deliveries_db_path))
        # The fake-fill entry point uses the default dedup db.
        monkeypatch.setattr("relay_core.dedup.DEDUP_DB_PATH", deployment.dedup_db_path)
        latest_trade_recorder.start_latest_trade_recorder()
        yield deployment
        latest_trade_recorder._reset()
        deployment.meta_db.close()
    _reset_for_tests()
    reset_relays()


class TestKept:
    def test_poller(self, deployment: _Deployment) -> None:
        deployment.poll()
        [latest] = deployment.kept()
        assert (latest.relay_id, latest.trade.orderId) == (_IBKR, "ORD1")
        assert latest.trade.raw == {"accountId": _ACCOUNT}
        assert not latest.is_made_up

    def test_listener(self, deployment: _Deployment) -> None:
        _send_and_mark(_IBKR, [_fill()], deployment.dedup_db_path)
        assert deployment.kept_order_ids() == ["ORD1"]

    def test_relay_without_a_notifier(self, deployment: _Deployment) -> None:
        """The user writes the code before the notifier exists."""
        deployment.relay.notifiers = []
        deployment.poll()
        assert deployment.kept_order_ids() == ["ORD1"]

    def test_every_notifier_failing(self, deployment: _Deployment) -> None:
        deployment.relay.notifiers = [_notifier(rejected_with(503))]
        with pytest.raises(NotificationError):
            deployment.poll()
        assert deployment.kept_order_ids() == ["ORD1"]
        assert not deployment.is_marked()


class TestNotKept:
    def test_replay(self, deployment: _Deployment) -> None:
        deployment.poll()
        latest_trade_recorder._reset()
        latest_trade_recorder.start_latest_trade_recorder()
        with connect(str(deployment.deliveries_db_path)) as conn:
            conn.execute("DELETE FROM latest_trades")
            conn.commit()
        deployment.poll(replay=1)
        assert deployment.relay.notifiers[0].send.call_count == 2  # type: ignore[attr-defined]  # a mock
        assert deployment.kept() == []

    def test_preliminary_fill(self, deployment: _Deployment) -> None:
        _send_no_mark(_IBKR, [_fill()])
        assert deployment.kept() == []

    def test_notifier_of_another_owner(self, deployment: _Deployment) -> None:
        deployment.relay.notifiers = [_notifier(owner_id=_OTHER_OWNER)]
        with pytest.raises(NotifierOwnerMismatchError):
            deployment.poll()
        assert deployment.kept() == []

    def test_send_that_is_not_recorded(self, deployment: _Deployment) -> None:
        """The web console off, a test delivery, a replay."""
        deployment.relay.records_deliveries = False
        deployment.poll()
        assert deployment.kept() == []

    def test_payload_without_trades(self, deployment: _Deployment) -> None:
        notify(
            [], WebhookPayloadTrades(broker="ibkr", relayId=_IBKR, data=[], errors=["x"]),
            relay_id=_IBKR, owner_id=_OWNER, record_deliveries=True,
        )
        assert deployment.kept() == []


class TestMadeUpFills:
    def test_kept_as_made_up_on_a_relay_that_gets_no_others(
        self, deployment: _Deployment,
    ) -> None:
        deployment.relay.is_fake_fill_only = True
        send_made_up_fills_and_mark(_IBKR, [_fill()])
        [latest] = deployment.kept()
        assert latest.is_made_up

    def test_not_kept_on_a_relay_that_is_connected_to_its_broker(
        self, deployment: _Deployment,
    ) -> None:
        send_made_up_fills_and_mark(_IBKR, [_fill()])
        assert deployment.is_marked()
        assert deployment.kept() == []

    def test_what_a_fill_says_of_itself_decides_nothing(self, deployment: _Deployment) -> None:
        """``raw`` comes from the broker."""
        _send_and_mark(_IBKR, [_fill(fakeFill=True)], deployment.dedup_db_path)
        [latest] = deployment.kept()
        assert not latest.is_made_up


class TestDeliveryIsNotAffected:
    """The trade is sent and marked, whatever becomes of its copy."""

    def _assert_delivered(self, deployment: _Deployment) -> None:
        deployment.relay.notifiers[0].send.assert_called_once()  # type: ignore[attr-defined]  # a mock
        assert deployment.is_marked()

    def test_trade_that_is_too_large(self, deployment: _Deployment) -> None:
        deployment.fills = [_fill(text="x" * MAX_TRADE_BYTES)]
        deployment.poll()
        self._assert_delivered(deployment)
        assert deployment.kept() == []

    def test_trade_that_cannot_be_written(self, deployment: _Deployment) -> None:
        with patch.object(
            OwnedLatestTrades, "record_trade", side_effect=sqlite3.OperationalError("disk full"),
        ):
            deployment.poll()
            self._assert_delivered(deployment)
            assert deployment.kept() == []

    def test_deliveries_db_that_cannot_be_opened(self, deployment: _Deployment) -> None:
        deployment.deliveries_db_path.write_bytes(b"not a database" * 100)
        deployment.poll()
        self._assert_delivered(deployment)

    def test_recording_that_hangs(self, deployment: _Deployment) -> None:
        may_go_on = threading.Event()

        def hang(*_: object, **__: object) -> bool:
            return may_go_on.wait(5)

        with patch.object(OwnedLatestTrades, "record_trade", hang):
            deployment.poll()
            # Sent and marked while the recording still hangs.
            self._assert_delivered(deployment)
            assert not may_go_on.is_set()
            may_go_on.set()
            latest_trade_recorder._reset()

    def test_nothing_of_the_trade_is_logged(
        self, deployment: _Deployment, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="deliveries.latest_trades")
        deployment.fills = [_fill(text="x" * MAX_TRADE_BYTES)]
        deployment.poll()
        latest_trade_recorder._reset()
        [line] = [
            record.getMessage() for record in caplog.records
            if record.name == "deliveries.latest_trades"
        ]
        assert line == "[ibkr] The latest trade was not kept (TradeTooLargeError)"
        assert _ACCOUNT not in caplog.text
