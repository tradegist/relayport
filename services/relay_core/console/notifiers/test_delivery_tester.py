"""Unit tests for the test delivery."""

import contextlib
import dataclasses
import json
import os
import sqlite3
import unittest
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import httpx

from relay_core.console.notifiers.delivery_tester import send_test
from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.limits import MAX_ROWS_PER_HOUR
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    NOW,
    OTHER_OWNER,
    OWNER,
    OWNER_DETAIL,
    FakeClock,
    QueueTestCase,
    RecordingQueuedNotifier,
    send_failure,
)
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.notifier.webhook.settings import WebhookSecrets, WebhookSettings
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

_NOW = "2026-01-01T00:00:00Z"

_OWNER = OwnerId("a" * 32)

_LONG_SECRET = "0123456789abcdef-signing-key"

_URL = "https://example.com/hook"


def _record(**overrides: Any) -> WebhookRecord:
    base = WebhookRecord(
        id="n1",
        owner_id=_OWNER,
        name="Prod hook",
        enabled=True,
        relays=None,
        settings=WebhookSettings(url=_URL),
        secrets=WebhookSecrets(secret=_LONG_SECRET),
        created_at=_NOW,
        updated_at=_NOW,
        turned_on_at=None, relayport_pause=None,
    )
    return dataclasses.replace(base, **overrides)


@contextlib.contextmanager
def _env(values: dict[str, str]) -> Iterator[None]:
    """Replace the whole environment, so no real notifier var leaks in."""
    with patch.dict(os.environ, values, clear=True):
        yield


class TestSendTest(unittest.TestCase):
    @patch("relay_core.notifier.webhook.notifier.httpx.post")
    def test_success(self, mock_post: MagicMock) -> None:
        mock_post.return_value = MagicMock(status_code=200)
        with _env({}):
            result = send_test(_record(), "ibkr", RelayId("ibkr"))
        self.assertTrue(result.ok)
        self.assertEqual(result.detail, "Delivered")
        self.assertGreaterEqual(result.durationMs, 0)

    @patch("relay_core.notifier.webhook.notifier.httpx.post")
    def test_payload_is_marked_and_carries_no_trades(self, mock_post: MagicMock) -> None:
        """A receiver that books trades must have nothing to book."""
        mock_post.return_value = MagicMock(status_code=200)
        with _env({}):
            send_test(_record(), "kraken", RelayId("3f9c2a7d"))
        self.assertEqual(mock_post.call_args.args[0], _URL)
        body = json.loads(mock_post.call_args.kwargs["content"])
        self.assertEqual(body["broker"], "kraken")
        self.assertEqual(body["relayId"], "3f9c2a7d")
        self.assertEqual(body["type"], "trades")
        self.assertEqual(body["data"], [])
        self.assertEqual(len(body["errors"]), 1)
        self.assertIn("test delivery", body["errors"][0])
        self.assertIn("X-Signature-256", mock_post.call_args.kwargs["headers"])

    @patch("relay_core.notifier.webhook.notifier.httpx.post")
    def test_http_rejection_reports_status_and_safe_context(self, mock_post: MagicMock) -> None:
        request = httpx.Request("POST", _URL)
        response = httpx.Response(401, json={"error": "bad signature"}, request=request)
        mock_post.return_value = response
        with _env({}), self.assertLogs("console.notifiers.delivery_tester") as logs:
            result = send_test(_record(), "ibkr", RelayId("ibkr"))
        self.assertIn(f"notifier {_record().id} rejected: HTTP 401", logs.output[0])
        self.assertFalse(result.ok)
        self.assertIn("HTTP 401", result.detail)
        self.assertIn("bad signature", result.detail)
        self.assertNotIn(_URL, result.detail)
        self.assertNotIn(_LONG_SECRET, result.detail)

    @patch("relay_core.notifier.webhook.notifier.httpx.post")
    def test_transport_error_reports_type_without_the_url(self, mock_post: MagicMock) -> None:
        mock_post.side_effect = httpx.ConnectError(f"cannot connect to {_URL}?token=SECRET")
        with _env({}):
            result = send_test(_record(), "ibkr", RelayId("ibkr"))
        self.assertFalse(result.ok)
        self.assertIn("ConnectError", result.detail)
        self.assertNotIn("SECRET", result.detail)
        self.assertNotIn("example.com", result.detail)

    @patch("relay_core.notifier.webhook.notifier.httpx.post")
    def test_unexpected_error_is_reported_generically(self, mock_post: MagicMock) -> None:
        mock_post.side_effect = RuntimeError("internal detail /app/secret/path")
        with _env({}), self.assertLogs("console.notifiers.delivery_tester", level="ERROR"):
            result = send_test(_record(), "ibkr", RelayId("ibkr"))
        self.assertFalse(result.ok)
        self.assertNotIn("internal detail", result.detail)

    @patch("relay_core.notifier.send_alert")
    @patch("relay_core.notifier.webhook.notifier.httpx.post")
    def test_a_failed_test_sends_no_alert_email(
        self, mock_post: MagicMock, mock_alert: MagicMock,
    ) -> None:
        mock_post.side_effect = httpx.ConnectError("down")
        with _env({}):
            send_test(_record(), "ibkr", RelayId("ibkr"))
        mock_alert.assert_not_called()


class TestTestRow(QueueTestCase):
    """A test of a notifier that writes rows: it counts as one row of its owner's hour."""

    def setUp(self) -> None:
        super().setUp()
        self.notifier = RecordingQueuedNotifier("n1")
        built = patch(
            "relay_core.console.notifiers.delivery_tester.build_notifier",
            return_value=self.notifier,
        )
        built.start()
        self.addCleanup(built.stop)

    def _send_test(self, *, now: int = NOW) -> tuple[bool, str]:
        result = send_test(_record(), "ibkr", RelayId("ibkr"), clock=FakeClock(now))
        return result.ok, result.detail

    def _use_rows(self, row_count: int, owner_id: OwnerId = OWNER) -> None:
        with connect() as conn:
            OwnedTradeQueue(conn, owner_id).count_rows(row_count, now=NOW)

    def test_last_row_of_the_hour_and_the_one_after(self) -> None:
        self._use_rows(MAX_ROWS_PER_HOUR - 1)
        self.assertEqual(self._send_test(), (True, "Delivered"))
        self.assertEqual(self._send_test(now=NOW + 49 * 60 + 1), (
            False, "Not added: at most 1,000 rows are written per hour. Try again in 12 minutes",
        ))
        self.assertEqual(
            self._send_test(now=NOW + 60 * 60 + 30)[1][-len("Try again in 1 minute"):],
            "Try again in 1 minute",
        )
        self.assertEqual(len(self.notifier.tests), 1)
        self.assertEqual(self._send_test(now=NOW + 61 * 60), (True, "Delivered"))

    def test_another_owners_rows_do_not_count(self) -> None:
        self._use_rows(MAX_ROWS_PER_HOUR, OTHER_OWNER)
        self.assertEqual(self._send_test(), (True, "Delivered"))

    def test_row_that_was_not_written_does_not_count(self) -> None:
        for error, left_count in (
            (send_failure("refused"), 1), (send_failure("not_sent"), 1),
            (send_failure("no_answer"), 0),
        ):
            with self.subTest(outcome=error.outcome):
                self.execute("DELETE FROM trade_queue_row_counts")
                self._use_rows(MAX_ROWS_PER_HOUR - 1)
                self.notifier.write_errors = [error]
                self.assertFalse(self._send_test()[0])
                self.assertEqual(self._send_test()[0], left_count == 1)

    def test_debug_inbox_does_not_count(self) -> None:
        self.notifier.are_rows_counted = False
        self._use_rows(MAX_ROWS_PER_HOUR)
        self.assertEqual(self._send_test(), (True, "Delivered"))

    def test_row_that_cannot_be_given_back_leaves_the_answer_as_it_is(self) -> None:
        self._use_rows(MAX_ROWS_PER_HOUR - 1)
        self.notifier.write_errors = [send_failure("refused")]
        with patch.object(
            OwnedTradeQueue, "give_back_rows",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.assertEqual(self._send_test(), (False, OWNER_DETAIL))
        # The row stays counted, so the next one is over the limit.
        self.assertIn("Not added: at most 1,000 rows", self._send_test()[1])
        self.assertEqual(
            sum("stays counted for an hour (OperationalError)" in line for line in self.log_lines),
            1,
        )


# The tests of the imported base class run in its own module.
del QueueTestCase


if __name__ == "__main__":
    unittest.main()
