"""Unit tests for the delivery retry worker."""

import asyncio
import dataclasses
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.notifiers import insert_notifier, update_notifier
from relay_core.deliveries import retries as retries_module
from relay_core.deliveries.retries import (
    prune_old_deliveries,
    retry_due_deliveries,
    run_delivery_retries,
    validate_delivery_settings,
)
from relay_core.deliveries.store import (
    DeliveryKey,
    connect,
    record_retry_outcome,
    record_send_outcome,
)
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.records import WebhookRecord, build_notifier, row_from_record
from relay_core.notifier.webhook_settings import WebhookSecrets, WebhookSettings
from relay_core.relay_id import RelayId
from shared import BuySell, Trade

_IBKR = RelayId("ibkr")
# A relay with an id of its own on the same broker: its payloads also say "ibkr".
_SECOND_RELAY_ON_IBKR = RelayId("3f9c2a7d")

_NOW = 1_800_000_000
_URL = "https://example.com/hook?token=do-not-log"
_KEY = DeliveryKey(delivery_id="d1", notifier_id="n1")

_PAYLOAD = WebhookPayloadTrades(
    broker="ibkr",
    relayId="ibkr",
    data=[Trade(
        source="flex", symbol="AAPL", assetClass="equity", side=BuySell.SELL,
        volume=1.0, price=100.0, cost=100.0, fee=0.0, orderId="ORD1",
        timestamp="2025-04-03T10:00:00", execIds=["TX1"], fillCount=1, raw={},
    )],
    errors=[],
)

_RECORD = WebhookRecord(
    id="n1",
    name="Prod hook",
    enabled=True,
    relays=None,
    settings=WebhookSettings(url=_URL),
    secrets=WebhookSecrets(secret="0123456789abcdef-signing-key"),
    created_at="2026-01-01T00:00:00Z",
    updated_at="2026-01-01T00:00:00Z",
)


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", _URL)
    return httpx.HTTPStatusError(
        f"Server error for url '{_URL}'", request=request,
        response=httpx.Response(status, request=request),
    )


class _RetryTestCase(unittest.TestCase):
    """A throwaway deliveries db and console db; WebhookNotifier.send is mocked."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.deliveries_db_path = str(Path(tmp.name) / "deliveries.db")
        self.console_db_path = str(Path(tmp.name) / "console.db")
        env_patcher = patch.dict(os.environ, {
            "DELIVERIES_DB_PATH": self.deliveries_db_path,
            "CONSOLE_DB_PATH": self.console_db_path,
            "DELIVERY_RETRY_DELAYS_S": "60,300,900",
        })
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop("DEBUG_WEBHOOK_PATH", None)

        send_patcher = patch("relay_core.notifier.webhook.WebhookNotifier.send")
        self.mock_send = send_patcher.start()
        self.addCleanup(send_patcher.stop)
        alert_patcher = patch.object(retries_module, "send_alert")
        self.mock_alert = alert_patcher.start()
        self.addCleanup(alert_patcher.stop)

    def _store_notifier(self, **overrides: Any) -> None:
        record = dataclasses.replace(_RECORD, **overrides)
        with connect_console_db() as conn:
            insert_notifier(conn, row_from_record(record))

    def _queue(
        self,
        key: DeliveryKey = _KEY,
        *,
        next_attempt_at: int = _NOW,
        has_debug_override: bool = False,
        relay_id: RelayId = _IBKR,
    ) -> None:
        with connect() as conn:
            record_send_outcome(
                conn, key, notifier_name="Prod hook", relay_id=relay_id, state="retrying",
                attempts=1, error="HTTP 503", now=_NOW - 60,
                payload_json=_PAYLOAD.model_dump_json(), next_attempt_at=next_attempt_at,
                has_debug_override=has_debug_override,
            )

    def _row(self, key: DeliveryKey = _KEY) -> dict[str, Any]:
        with connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM deliveries WHERE delivery_id = ? AND notifier_id = ?",
                (key.delivery_id, key.notifier_id),
            ).fetchone()
        return dict(row)

    def _run(self, now: int = _NOW) -> int:
        return retry_due_deliveries(clock=lambda: now)


class TestRetryDueDeliveries(_RetryTestCase):
    def test_nothing_due(self) -> None:
        self._store_notifier()
        self._queue(next_attempt_at=_NOW + 1)
        self.assertEqual(self._run(), 0)
        self.mock_send.assert_not_called()
        self.assertEqual(self._row()["state"], "retrying")

    def test_successful_retry_marks_delivered_and_drops_the_payload(self) -> None:
        self._store_notifier()
        self._queue()
        self.assertEqual(self._run(), 1)

        self.mock_send.assert_called_once_with(_PAYLOAD)
        row = self._row()
        self.assertEqual(row["state"], "delivered")
        self.assertEqual((row["attempts"], row["retry_count"]), (2, 1))
        self.assertIsNone(row["payload"])
        self.assertEqual(row["updated_at"], _NOW)
        self.mock_alert.assert_not_called()

    def test_resent_payload_keeps_its_delivery_id(self) -> None:
        self._store_notifier()
        self._queue()
        self._run()
        sent: WebhookPayloadTrades = self.mock_send.call_args.args[0]
        self.assertEqual(sent.deliveryId, _PAYLOAD.deliveryId)

    def test_failed_retry_is_rescheduled_with_the_next_delay(self) -> None:
        self._store_notifier()
        self._queue()
        self.mock_send.side_effect = _http_error(503)
        self._run()

        row = self._row()
        self.assertEqual(row["state"], "retrying")
        self.assertEqual((row["attempts"], row["retry_count"]), (2, 1))
        # Delays are 60,300,900: the first retry ran, the second is in 300 s.
        self.assertEqual(row["next_attempt_at"], _NOW + 300)
        self.assertIsNotNone(row["payload"])
        self.mock_alert.assert_not_called()

    def test_gives_up_after_the_last_delay_and_alerts(self) -> None:
        self._store_notifier()
        self._queue()
        self.mock_send.side_effect = _http_error(503)
        now = _NOW
        for _ in range(3):  # one retry per configured delay
            self._run(now)
            now += 1000

        row = self._row()
        self.assertEqual(row["state"], "failed")
        self.assertEqual((row["attempts"], row["retry_count"]), (4, 3))
        self.assertEqual(row["last_error"], "HTTP 503")
        self.assertIsNone(row["payload"])
        self.assertIsNone(row["next_attempt_at"])
        self.assertEqual(self.mock_send.call_count, 3)

        self.mock_alert.assert_called_once()
        alert = self.mock_alert.call_args.kwargs
        self.assertEqual(alert["key"], "delivery-abandoned:n1")
        self.assertIn("Prod hook (ibkr)", alert["subject"])
        self.assertIn("HTTP 503", alert["subject"])
        # Neither the trade nor the unredacted destination leaves the host.
        self.assertNotIn("AAPL", alert["body"])
        self.assertNotIn("do-not-log", alert["body"])

        # A further cycle finds nothing left to do.
        self.assertEqual(self._run(now), 0)

    def test_rejected_payload_is_not_retried_again(self) -> None:
        self._store_notifier()
        self._queue()
        self.mock_send.side_effect = _http_error(400)
        self._run()
        row = self._row()
        self.assertEqual((row["state"], row["last_error"]), ("failed", "HTTP 400"))
        self.mock_alert.assert_called_once()

    def test_failure_is_logged_without_the_destination(self) -> None:
        self._store_notifier()
        self._queue()
        self.mock_send.side_effect = _http_error(503)
        with self.assertLogs("deliveries.retries", level="WARNING") as captured:
            self._run()
        self.assertNotIn("do-not-log", "\n".join(captured.output))

    def test_retry_uses_the_current_configuration(self) -> None:
        self._store_notifier(settings=WebhookSettings(url="https://fixed.example.com/hook"))
        self._queue()
        with patch(
            "relay_core.deliveries.retries.build_notifier", wraps=build_notifier,
        ) as spy:
            self._run()
        built_from: WebhookRecord = spy.call_args.args[0]
        self.assertEqual(built_from.settings.url, "https://fixed.example.com/hook")

    def test_deleted_notifier_ends_the_retry_as_failed(self) -> None:
        self._queue()  # no notifier stored
        self._run()
        row = self._row()
        self.assertEqual((row["state"], row["last_error"]), ("failed", "Notifier was deleted"))
        self.assertEqual((row["attempts"], row["retry_count"]), (1, 0))
        self.assertIsNone(row["payload"])
        self.mock_send.assert_not_called()
        self.mock_alert.assert_not_called()

    def test_paused_notifier_ends_the_retry_as_skipped(self) -> None:
        self._store_notifier(enabled=False)
        self._queue()
        self._run()
        row = self._row()
        self.assertEqual(row["state"], "skipped")
        # The failure that queued it stays readable.
        self.assertEqual(row["last_error"], "HTTP 503")
        self.assertIsNone(row["payload"])
        self.mock_send.assert_not_called()

    def test_notifier_turned_back_on_before_the_retry_is_due_gets_it(self) -> None:
        """Only a retry that comes due while its notifier is paused is dropped."""
        self._store_notifier(enabled=False)
        self._queue(next_attempt_at=_NOW + 300)
        self.assertEqual(self._run(_NOW), 0)  # paused, not due yet: left alone
        self.assertEqual(self._row()["state"], "retrying")

        with connect_console_db() as conn:
            update_notifier(conn, row_from_record(dataclasses.replace(_RECORD, enabled=True)))
        self._run(_NOW + 300)

        self.mock_send.assert_called_once_with(_PAYLOAD)
        self.assertEqual(self._row()["state"], "delivered")

    def test_retry_of_a_second_relay_on_the_broker_goes_to_its_own_notifier(self) -> None:
        """The scope is checked against the relay id; the payload's relay is the broker."""
        self._store_notifier(relays=[_SECOND_RELAY_ON_IBKR])
        self._queue(relay_id=_SECOND_RELAY_ON_IBKR)
        self._run()
        self.mock_send.assert_called_once_with(_PAYLOAD)
        self.assertEqual(self._row()["state"], "delivered")

    def test_notifier_of_the_other_relay_on_the_broker_does_not_get_the_retry(self) -> None:
        """Same broker, different relay: a broker name must not put it in scope."""
        self._store_notifier(relays=[_IBKR])
        self._queue(relay_id=_SECOND_RELAY_ON_IBKR)
        self._run()
        self.mock_send.assert_not_called()
        self.assertEqual(self._row()["state"], "skipped")

    def test_notifier_moved_to_another_relay_ends_the_retry_as_skipped(self) -> None:
        self._store_notifier(relays=["kraken"])
        self._queue()
        self._run()
        self.assertEqual(self._row()["state"], "skipped")
        self.mock_send.assert_not_called()

    def test_retry_queued_for_the_debug_inbox_is_dropped_once_it_is_off(self) -> None:
        """A made-up fill queued under DEBUG_WEBHOOK_PATH never reaches the real URL."""
        self._store_notifier()
        self._queue(has_debug_override=True)  # DEBUG_WEBHOOK_PATH is unset (setUp)
        with self.assertLogs("deliveries.retries", level="WARNING") as captured:
            self.assertEqual(self._run(), 1)

        self.mock_send.assert_not_called()
        row = self._row()
        self.assertEqual(
            (row["state"], row["last_error"]),
            ("failed", "Queued for the debug inbox; DEBUG_WEBHOOK_PATH is now unset"),
        )
        self.assertEqual((row["attempts"], row["retry_count"]), (1, 0))
        self.assertIsNone(row["payload"])
        self.assertIsNone(row["next_attempt_at"])
        self.mock_alert.assert_not_called()
        self.assertNotIn("do-not-log", "\n".join(captured.output))

    def test_retry_queued_for_the_debug_inbox_is_sent_while_it_is_on(self) -> None:
        self._store_notifier()
        self._queue(has_debug_override=True)
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "local-dev"}):
            self._run()
        self.mock_send.assert_called_once_with(_PAYLOAD)
        self.assertEqual(self._row()["state"], "delivered")

    def test_unreadable_stored_payload_fails_without_echoing_it(self) -> None:
        self._store_notifier()
        with connect() as conn:
            record_send_outcome(
                conn, _KEY, notifier_name="Prod hook", relay_id=_IBKR, state="retrying",
                attempts=1, error="HTTP 503", now=_NOW - 60,
                payload_json='{"broker":"ibkr","account":"SECRET-ACCOUNT"}',
                next_attempt_at=_NOW,
            )
        with self.assertLogs("deliveries.retries", level="ERROR") as captured:
            self._run()
        row = self._row()
        self.assertEqual((row["state"], row["last_error"]), ("failed", "RuntimeError"))
        self.assertNotIn("SECRET-ACCOUNT", "\n".join(captured.output))
        self.mock_send.assert_not_called()

    def test_one_broken_delivery_does_not_stop_the_others(self) -> None:
        self._store_notifier()
        other = DeliveryKey(delivery_id="d2", notifier_id="n1")
        self._queue()
        self._queue(other)
        calls = {"count": 0}

        def flaky(*args: Any, **kwargs: Any) -> bool:
            calls["count"] += 1
            if calls["count"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return record_retry_outcome(*args, **kwargs)

        with patch("relay_core.deliveries.retries.record_retry_outcome", flaky), \
             self.assertLogs("deliveries.retries", level="ERROR"):
            self.assertEqual(self._run(), 2)
        self.assertEqual(self._row()["state"], "retrying")  # tried again next cycle
        self.assertEqual(self._row(other)["state"], "delivered")


class TestPruneAndSettings(_RetryTestCase):
    def test_prune_uses_the_retention_setting(self) -> None:
        with connect() as conn:
            record_send_outcome(
                conn, _KEY, notifier_name="n", relay_id=_IBKR, state="delivered",
                attempts=1, error=None, now=_NOW - 8 * 86400,
            )
        with patch.dict(os.environ, {"DELIVERY_RETENTION_DAYS": "7"}):
            self.assertEqual(prune_old_deliveries(clock=lambda: _NOW), 1)

    def test_validate_rejects_a_bad_value_at_boot(self) -> None:
        validate_delivery_settings()
        with patch.dict(os.environ, {"DELIVERY_RETRY_DELAYS_S": "soon"}), \
             self.assertRaises(SystemExit):
            validate_delivery_settings()


class TestRunDeliveryRetries(unittest.IsolatedAsyncioTestCase):
    """The loop survives failures; asyncio.sleep is mocked to end it."""

    async def _run_cycles(self, cycles: int) -> None:
        sleeps = [None] * (cycles - 1) + [asyncio.CancelledError()]
        with patch(
            "relay_core.deliveries.retries.asyncio.sleep",
            new_callable=AsyncMock, side_effect=sleeps,
        ), self.assertRaises(asyncio.CancelledError):
            await run_delivery_retries()

    async def test_prunes_once_and_retries_every_cycle(self) -> None:
        with patch.object(retries_module, "prune_old_deliveries") as prune, \
             patch.object(retries_module, "retry_due_deliveries") as retry:
            await self._run_cycles(3)
        self.assertEqual(prune.call_count, 1)
        self.assertEqual(retry.call_count, 3)

    async def test_failures_do_not_end_the_loop(self) -> None:
        prune = MagicMock(side_effect=sqlite3.OperationalError("disk I/O error"))
        retry = MagicMock(side_effect=[RuntimeError("boom"), 0])
        with patch.object(retries_module, "prune_old_deliveries", prune), \
             patch.object(retries_module, "retry_due_deliveries", retry), \
             self.assertLogs("deliveries.retries", level="ERROR"):
            await self._run_cycles(2)
        self.assertEqual(retry.call_count, 2)
        # A failed prune is not repeated every cycle.
        self.assertEqual(prune.call_count, 1)
