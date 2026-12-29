"""Tests of the email about errors that no notifier of a relay can carry."""

import asyncio
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from relay_core import BrokerRelay, ListenerConfig, OnMessageResult, PollerConfig
from relay_core.alerter import AlertResult
from relay_core.context import _reset, get_relay, init_relays
from relay_core.dedup import init_db
from relay_core.deliveries.trade_queue.test_support import RecordingQueuedNotifier
from relay_core.listener_engine import DebounceBuffer, _handle_event, _send_and_mark
from relay_core.notifier import notify
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.webhook.notifier import WebhookConfig, WebhookNotifier
from relay_core.owner_id import OwnerId
from relay_core.poller_engine import init_meta_db, poll_once
from relay_core.relay_id import RelayId
from relay_core.unsent_errors import EMAIL_INTERVAL_S, UnsentErrorEmails
from shared import BuySell, Fill, to_epoch

_IBKR = RelayId("ibkr")
_KRAKEN = RelayId("kraken")
_OWNER = OwnerId("a" * 32)
_ERROR = "ZZ-ACCOUNT fill of ZZSYMBOL has no price"


def _webhook() -> WebhookNotifier:
    return WebhookNotifier(
        WebhookConfig(url="https://example.com/hook", secret="0123456789abcdef"),
        instance_label="w1", owner_id=_OWNER,
    )


def _sheet() -> RecordingQueuedNotifier:
    return RecordingQueuedNotifier("q1", owner_id=_OWNER)


class TestUnsentErrorEmails(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 0.0
        self.emails = UnsentErrorEmails(clock=lambda: self.now)
        self.alert_owner = MagicMock(return_value="sent")
        patcher = patch("relay_core.unsent_errors.alert_owner", self.alert_owner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _tell(
        self, *notifiers: BaseNotifier, errors: tuple[str, ...] = (_ERROR,),
        relay_id: RelayId = _IBKR, owner_id: OwnerId | None = _OWNER,
    ) -> int:
        """Tell the owner, and return how many emails there were so far."""
        self.emails.tell_owner(errors, notifiers, relay_id=relay_id, owner_id=owner_id)
        return self.alert_owner.call_count

    def test_only_when_no_notifier_carries_errors(self) -> None:
        self.assertEqual(self._tell(_webhook()), 0)
        self.assertEqual(self._tell(_sheet(), _webhook()), 0)
        self.assertEqual(self._tell(), 0)
        self.assertEqual(self._tell(_sheet(), errors=()), 0)
        self.assertEqual(self._tell(_sheet(), owner_id=None), 0)
        self.assertEqual(self._tell(_sheet(), _sheet()), 1)
        self.assertEqual(self.alert_owner.call_args.args, (_OWNER,))

    def test_one_email_per_relay_and_day(self) -> None:
        self.assertEqual(self._tell(_sheet()), 1)
        self.now += EMAIL_INTERVAL_S - 1
        self.assertEqual(self._tell(_sheet()), 1)
        self.assertEqual(self._tell(_sheet(), relay_id=_KRAKEN), 2)
        self.now += 1
        self.assertEqual(self._tell(_sheet()), 3)

    def test_email_that_failed_is_tried_again(self) -> None:
        outcomes: list[AlertResult | Exception] = ["failed", RuntimeError(_ERROR), "sent"]
        self.alert_owner.side_effect = outcomes
        with self.assertLogs("unsent_errors", "ERROR") as logs:
            for expected in (1, 2, 3, 3):
                self.assertEqual(self._tell(_sheet()), expected)
        self.assertNotIn("ZZ", "".join(logs.output))

    def test_email_holds_a_count_and_never_an_error(self) -> None:
        self._tell(_sheet(), errors=(_ERROR, _ERROR))
        said = " ".join(self.alert_owner.call_args.kwargs.values())
        self.assertIn("2 error(s)", said)
        self.assertNotIn("ZZ", said)


def _make_fill() -> Fill:
    return Fill(
        source="flex", symbol="AAPL", assetClass="equity", side=BuySell.SELL, volume=1.0,
        price=100.0, cost=100.0, fee=0.0, execId="TX1", orderId="ORD1",
        timestamp="2025-04-03T10:00:00", raw={},
    )


class TestEnginesTellTheOwner(unittest.IsolatedAsyncioTestCase):
    """Each place where an engine meets errors, on a relay with a queued notifier only."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.dedup_path = str(directory / "dedup.db")
        self.dedup_conn = init_db(self.dedup_path)
        self.addCleanup(self.dedup_conn.close)
        self.meta_conn = init_meta_db(str(directory / "meta.db"))
        self.addCleanup(self.meta_conn.close)
        self.events: list[str] = []
        self.emails = MagicMock()
        self.emails.tell_owner.side_effect = self._record_email
        for patcher in (
            patch.dict("os.environ", {
                "FX_RATES_ENABLED": "false",
                "DELIVERIES_DB_PATH": str(directory / "deliveries.db"),
            }),
            patch("relay_core.poller_engine.log_fills"),
            patch("relay_core.listener_engine.log_fills"),
            patch("relay_core.listener_engine.UNSENT_ERROR_EMAILS", self.emails),
            patch("relay_core.poller_engine.UNSENT_ERROR_EMAILS", self.emails),
            patch("relay_core.listener_engine.notify", self._notify),
            patch("relay_core.poller_engine.notify", self._notify),
            patch("relay_core.listener_engine.mark_with_retries", self._mark),
            patch("relay_core.poller_engine.mark_with_retries", self._mark),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fills: list[Fill] = []
        _reset()
        init_relays([BrokerRelay(
            id=_IBKR, broker="ibkr", name="ibkr", notifiers=[_sheet()], owner_id=_OWNER,
            records_deliveries=True,
            poller_configs=[PollerConfig(
                fetch=lambda: "raw", parse=lambda _: (self.fills, [_ERROR]), interval=600,
            )],
        )])
        self.addCleanup(_reset)

    def _notify(self, *_: Any, **__: Any) -> None:
        self.events.append("notify")

    def _mark(self, _conn: object, mark: Callable[[], None]) -> None:
        self.events.append("mark")
        mark()

    def _record_email(self, errors: list[str], *_: Any, **__: Any) -> None:
        self.events.append(f"email about {len(errors)}")

    def _poll(self) -> None:
        poll_once(_IBKR, dedup_conn=self.dedup_conn, meta_conn=self.meta_conn)

    def _listen(self, *results: OnMessageResult) -> None:
        async def on_message(_: dict[str, Any]) -> list[OnMessageResult]:
            return list(results)

        get_relay(_IBKR).listener_config = ListenerConfig(
            connect=AsyncMock(), on_message=on_message, event_filter=lambda _: True,
        )

    def _buffer_of_fresh_fills(self, *, retry_delays_s: tuple[float, ...]) -> DebounceBuffer:
        """A buffer whose clock is at the time of ``_make_fill()``, so that it is not stale."""
        return DebounceBuffer(
            _IBKR, 0, self.dedup_path, retry_delays_s=retry_delays_s,
            clock=lambda: to_epoch(_make_fill().timestamp),
        )

    def test_poll_without_a_new_fill(self) -> None:
        self._poll()
        self.assertEqual(self.events, ["email about 1"])
        call = self.emails.tell_owner.call_args
        self.assertEqual(call.kwargs, {"relay_id": _IBKR, "owner_id": _OWNER})
        self.assertEqual(call.args[1], get_relay(_IBKR).notifiers)

    def test_poll_with_a_trade_and_an_error(self) -> None:
        self.fills = [_make_fill()]
        self._poll()
        self.assertEqual(self.events, ["notify", "mark", "email about 1"])

    def test_listener_with_a_trade_and_an_error(self) -> None:
        _send_and_mark(_IBKR, [_make_fill()], self.dedup_path, [_ERROR])
        self.assertEqual(self.events, ["notify", "mark", "email about 1"])

    def test_no_email_when_the_send_failed_and_comes_again(self) -> None:
        with patch("relay_core.listener_engine.notify", side_effect=RuntimeError), \
             self.assertRaises(RuntimeError):
            _send_and_mark(_IBKR, [_make_fill()], self.dedup_path, [_ERROR])
        self.assertEqual(self.events, [])

    def test_listener_with_errors_and_only_known_fills(self) -> None:
        """Through the real ``notify()``, which has nothing to queue here."""
        _send_and_mark(_IBKR, [_make_fill()], self.dedup_path)
        self.events.clear()
        with patch("relay_core.listener_engine.notify", notify), \
             patch("relay_core.notifier.log_payload"):
            _send_and_mark(_IBKR, [_make_fill()], self.dedup_path, [_ERROR])
        self.assertEqual(self.events, ["email about 1"])

    async def test_listener_batch_that_is_dropped(self) -> None:
        """The send keeps failing, so the errors of the batch reach no notifier."""
        buffer = self._buffer_of_fresh_fills(retry_delays_s=())
        with patch("relay_core.listener_engine.notify", side_effect=RuntimeError), \
             patch("relay_core.listener_engine._send_alert_in_a_thread", AsyncMock()), \
             self.assertLogs("relay_core.listener_engine", "ERROR"):
            await buffer.send_now([_make_fill()], [_ERROR])
            await asyncio.gather(*buffer._background_tasks)
        self.assertEqual(self.events, ["email about 1"])

    async def test_no_email_while_a_failed_batch_waits_for_its_retry(self) -> None:
        buffer = self._buffer_of_fresh_fills(retry_delays_s=(600,))
        with patch("relay_core.listener_engine.notify", side_effect=RuntimeError), \
             self.assertLogs("relay_core.listener_engine", "ERROR"):
            await buffer.send_now([_make_fill()], [_ERROR])
            await asyncio.gather(*buffer._background_tasks)
        for timer in buffer._flush_tasks.values():
            timer.cancel()
        self.assertEqual(self.events, [])

    async def test_listener_event_without_a_fill(self) -> None:
        self._listen(OnMessageResult(fill=None, error=_ERROR))
        await _handle_event(_IBKR, {}, DebounceBuffer(_IBKR, 0, self.dedup_path))
        self.assertEqual(self.events, ["email about 1"])

    async def test_listener_event_whose_fills_are_all_stale(self) -> None:
        self._listen(
            OnMessageResult(fill=None, error=_ERROR), OnMessageResult(fill=_make_fill(), mark=True),
        )
        with patch("relay_core.listener_engine._send_alert_in_a_thread", AsyncMock()):
            await _handle_event(_IBKR, {}, DebounceBuffer(_IBKR, 0, self.dedup_path))
        self.assertEqual(self.events, ["email about 1"])


if __name__ == "__main__":
    unittest.main()
