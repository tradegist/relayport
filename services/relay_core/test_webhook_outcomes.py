"""What a webhook notifier does for each answer of its receiver, end to end.

Everything here runs the real webhook notifier; only the request to the
receiver (``post_to_receiver``) is faked. For each answer the tests pin the request, the attempts, the log
lines, the alert email, the delivery rows, whether the fills are marked and
what a test delivery reports.

Notifiers are built through the entry points the relay itself uses
(``load_notifiers`` for env, a stored row for the web console), so the tests
do not depend on where the webhook code lives.
"""

import contextlib
import hashlib
import hmac
import http
import json
import logging
import os
import re
import sqlite3
import tempfile
import traceback
import unittest
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx

from relay_core import BrokerRelay
from relay_core.console.notifiers.delivery_tester import send_test
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers
from relay_core.context import _reset, init_relays
from relay_core.dedup import get_processed_ids, init_db
from relay_core.deliveries.retries import retry_due_deliveries
from relay_core.deliveries.store import DeliveryKey, OwnedDeliveries
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.listener_engine import send_made_up_fills_and_mark
from relay_core.notifier import (
    NotificationError,
    is_transient_failure,
    load_notifiers,
    notify,
)
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.records import build_notifier, record_from_row, row_from_record
from relay_core.notifier.webhook.exchange import (
    BrokenConnectionError,
    ConnectError,
    ConnectTimeoutError,
    ExchangeTimeoutError,
    ReceiverAnswer,
)
from relay_core.notifier.webhook.test_support import POST_TO_RECEIVER, receiver_answer
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import BuySell, Fill, Trade

_IBKR = RelayId("ibkr")
_OWNER = OwnerId("a" * 32)
_URL = "https://example.com/hook/TOKEN"
# What a log line, an alert email or an exception may show of it.
_REDACTED_URL = "https://example.com/hook/***"
_PEER_URL = "https://example.com/peer/PEER"
_SECRET = "0123456789abcdef-signing-key"
_NOW = 1_800_000_000


@dataclass(frozen=True)
class _Case:
    """One answer of the receiver, and everything that follows from it."""

    name: str
    # A status to answer with, or an exception the request raises.
    answer: int | Exception
    # Tried again at once (NOTIFY_RETRIES) and later (queue, listener backoff).
    is_retried: bool
    # The short reason: stored, in subjects, and in a console notifier's logs.
    reason: str
    # The full text, shown for an env notifier only.
    full_text: str
    # What a test delivery reports, and the line it logs.
    test_detail: str
    test_log: str


def _status_text(status_line: str, kind: str, status: int) -> str:
    return (
        f"{kind} '{status_line}' for url '{_REDACTED_URL}'\n"
        "For more information check: "
        f"https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/{status}"
        ' — x-request-id=req-1 — body: {"error":"no"}'
    )


def _status_case(status: int, phrase: str, kind: str, *, is_retried: bool) -> _Case:
    line = f"{status} {phrase}"
    return _Case(
        name=str(status), answer=status, is_retried=is_retried, reason=f"HTTP {status}",
        full_text=_status_text(line, kind, status),
        test_detail=f'HTTP {line} — x-request-id=req-1 — body: {{"error":"no"}}',
        test_log=f"Test delivery to notifier n1 rejected: HTTP {status}",
    )


def _transport_case(exc: Exception) -> _Case:
    kind = type(exc).__name__
    return _Case(
        name=kind, answer=exc, is_retried=True, reason=kind, full_text=str(exc),
        test_detail=f"Could not reach the destination ({kind})",
        test_log=f"Test delivery to notifier n1 failed: {kind}",
    )


def _unexpected_case(exc: Exception) -> _Case:
    """Not a ``ReceiverError``: nothing says that trying again can help."""
    kind = type(exc).__name__
    return _Case(
        name=kind, answer=exc, is_retried=False, reason=kind, full_text=str(exc),
        test_detail="Unexpected error — see the relay logs",
        test_log="Test delivery to notifier n1 failed unexpectedly",
    )


_FAILURES = [
    _status_case(302, "Found", "Redirect response", is_retried=False),
    _status_case(400, "Bad Request", "Client error", is_retried=False),
    _status_case(404, "Not Found", "Client error", is_retried=False),
    _status_case(429, "Too Many Requests", "Client error", is_retried=False),
    _status_case(500, "Internal Server Error", "Server error", is_retried=True),
    _status_case(503, "Service Unavailable", "Server error", is_retried=True),
    _transport_case(ConnectError("no connection (ClientConnectorError)")),
    _transport_case(ConnectTimeoutError("no connection in time")),
    _transport_case(ExchangeTimeoutError("no answer in time")),
    _transport_case(BrokenConnectionError("the connection broke (ServerDisconnectedError)")),
    _unexpected_case(httpx.InvalidURL("bad url")),
    _unexpected_case(UnicodeError("label too long")),
    _unexpected_case(RuntimeError("boom")),
]


def _answer(case_answer: int | Exception) -> ReceiverAnswer:
    if isinstance(case_answer, Exception):
        raise case_answer
    is_success = 200 <= case_answer < 300
    return receiver_answer(
        case_answer, reason_phrase=http.HTTPStatus(case_answer).phrase,
        headers={"X-Request-Id": "req-1", "Content-Type": "application/json"},
        # The body of a success is not read.
        body=b"" if is_success else b'{"error":"no"}',
    )


class _FakeReceivers:
    """Stands in for ``post_to_receiver``: one URL answers as told, any other with 200."""

    def __init__(self, answer: int | Exception) -> None:
        self.answer = answer
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, url: str, **kwargs: Any) -> ReceiverAnswer:
        self.requests.append((url, kwargs))
        return _answer(self.answer if url == _URL else 200)

    def count(self, url: str) -> int:
        return sum(1 for sent_to, _ in self.requests if sent_to == url)


def _row(notifier_id: str = "n1", url: str = _URL, name: str = "Prod hook") -> NotifierRow:
    return NotifierRow(
        id=notifier_id, owner_id=_OWNER, type="webhook", name=name, enabled=True, relays=None,
        settings_json=json.dumps({"url": url, "headerName": "X-Custom"}),
        secrets_json=json.dumps({"secret": _SECRET, "headerValue": "header-value"}),
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-02T00:00:00Z",
        turned_on_at=None, relayport_pause=None,
    )


def _stored_notifier(notifier_id: str = "n1", url: str = _URL) -> BaseNotifier:
    return build_notifier(record_from_row(_row(notifier_id, url)))


def _env_notifier(url: str = _URL, header_value: str = "") -> BaseNotifier:
    with patch.dict(os.environ, {
        "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": url, "WEBHOOK_SECRET": _SECRET,
        **({"WEBHOOK_HEADER_NAME": "X-Custom", "WEBHOOK_HEADER_VALUE": header_value}
           if header_value else {}),
    }):
        return load_notifiers()[0]


def _payload() -> WebhookPayloadTrades:
    return WebhookPayloadTrades(
        broker="ibkr", relayId="ibkr",
        data=[Trade(
            source="flex", symbol="AAPL", assetClass="equity", side=BuySell.SELL,
            volume=2.0, price=100.0, cost=200.0, fee=1.0, orderId="ORD1",
            timestamp="2025-04-03T10:00:00", execIds=["TX1"], fillCount=1, raw={},
        )],
        errors=[],
    )


def _fill() -> Fill:
    return Fill(
        execId="TX1", orderId="ORD1", symbol="AAPL", assetClass="equity", side=BuySell.SELL,
        orderType=None, price=100.0, volume=2.0, cost=200.0, fee=1.0,
        timestamp="2025-04-03T10:00:00", source="commissionReportEvent", raw={},
    )


class _OutcomeTestCase(unittest.TestCase):
    """Throwaway databases, no sleeps, no emails, and no notifier env vars."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        # The whole environment is replaced, so no real notifier var leaks in.
        env_patcher = patch.dict(os.environ, {"FX_RATES_ENABLED": "false"}, clear=True)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.mock_sleep = self._patch("relay_core.notifier.time.sleep")
        self.mock_alert = self._patch("relay_core.notifier.send_alert")
        self.mock_retry_alert = self._patch("relay_core.deliveries.retries.send_alert")
        self._patch("relay_core.notifier.log_payload")
        self._patch("relay_core.listener_engine.log_fills")
        # Failing cases run in subtests, each with its own files.
        self._use_new_databases("initial")

    def _patch(self, target: str) -> MagicMock:
        patcher = patch(target)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def _use_new_databases(self, name: str) -> None:
        self.dedup_path = self.dir / f"{name}-dedup.db"
        os.environ["DELIVERIES_DB_PATH"] = str(self.dir / f"{name}-deliveries.sqlite")
        os.environ["CONSOLE_DB_PATH"] = str(self.dir / f"{name}-console.sqlite")

    @contextlib.contextmanager
    def _case(self, case: _Case, variant: str = "") -> Iterator[_FakeReceivers]:
        for mock in (self.mock_sleep, self.mock_alert, self.mock_retry_alert):
            mock.reset_mock()
        self._use_new_databases(f"{case.name}{variant}")
        receivers = _FakeReceivers(case.answer)
        with self.subTest(case=case.name, variant=variant), \
             patch(POST_TO_RECEIVER, new=receivers), \
             patch("relay_core.dedup.DEDUP_DB_PATH", str(self.dedup_path)):
            yield receivers

    def _rows(self) -> dict[str, dict[str, Any]]:
        with connect_deliveries_db() as conn:
            conn.row_factory = sqlite3.Row
            return {
                row["notifier_id"]: dict(row) for row in conn.execute("SELECT * FROM deliveries")
            }


def _messages(records: list[logging.LogRecord]) -> list[str]:
    return [record.getMessage() for record in records]


class TestRequest(_OutcomeTestCase):
    def test_request_of_a_stored_notifier(self) -> None:
        with patch(POST_TO_RECEIVER, new=_FakeReceivers(200)) as receivers:
            _stored_notifier().send(_payload())
        [(url, kwargs)] = receivers.requests
        body = _payload().model_dump_json(indent=2)
        self.assertEqual(url, _URL)
        self.assertEqual(kwargs, {
            "body": body.encode(),
            "headers": {
                "Content-Type": "application/json",
                "X-Signature-256": "sha256=" + hmac.new(
                    _SECRET.encode(), body.encode(), hashlib.sha256,
                ).hexdigest(),
                "X-Delivery-Id": _payload().deliveryId,
                "X-Custom": "header-value",
            },
        })
        self.assertEqual(json.loads(body)["data"][0]["volume"], -2.0)

    def test_request_of_an_env_notifier_has_no_custom_header(self) -> None:
        with patch(POST_TO_RECEIVER, new=_FakeReceivers(200)) as receivers:
            _env_notifier().send(_payload())
        [(url, kwargs)] = receivers.requests
        self.assertEqual(url, _URL)
        self.assertEqual(
            sorted(kwargs["headers"]), ["Content-Type", "X-Delivery-Id", "X-Signature-256"],
        )

    def test_debug_inbox_replaces_the_destination(self) -> None:
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "inbox"}), \
             patch(POST_TO_RECEIVER, new=_FakeReceivers(200)) as receivers:
            _stored_notifier().send(_payload())
            _env_notifier().send(_payload())
        self.assertEqual(
            [url for url, _ in receivers.requests],
            ["http://debug:9000/debug/webhook/inbox"] * 2,
        )


class TestSuccess(_OutcomeTestCase):
    def test_log_lines(self) -> None:
        for notifier, owner_id, line in (
            (_env_notifier(), None, "Webhook sent — status 200"),
            (_stored_notifier(), _OWNER, "WebhookNotifier n1: webhook sent — status 200"),
        ):
            with self.subTest(line=line), patch(POST_TO_RECEIVER, new=_FakeReceivers(200)), \
                 self.assertLogs(level="INFO") as logs:
                notify([notifier], _payload(), relay_id=_IBKR, owner_id=owner_id)
            self.assertEqual(_messages(logs.records), [line])

    def test_delivery_is_recorded_and_the_fill_marked(self) -> None:
        relay = _relay([_stored_notifier()])
        case = _Case("200", 200, False, "", "", "Delivered", "")
        with self._case(case):
            _dispatch_through_the_listener(relay)
            row = self._rows()["n1"]
            self.assertEqual((row["state"], row["attempts"]), ("delivered", 1))
            self.assertTrue(_is_marked(self.dedup_path))
            result = send_test(record_from_row(_row()), "ibkr", _IBKR)
        self.assertEqual((result.ok, result.detail), (True, "Delivered"))
        self.mock_alert.assert_not_called()


class TestFailureOfTheOnlyNotifier(_OutcomeTestCase):
    def test_attempts_logs_and_alert(self) -> None:
        for case in _FAILURES:
            for kind, shown in (("env", case.full_text), ("console", case.reason)):
                notifier = _env_notifier() if kind == "env" else _stored_notifier()
                who = "WebhookNotifier" if kind == "env" else "WebhookNotifier n1"
                with self._case(case, kind) as receivers:
                    with self.assertLogs(level="INFO") as logs, \
                         self.assertRaises(NotificationError) as raised:
                        notify(
                            [notifier], _payload(), relay_id=_IBKR,
                            owner_id=notifier.owner_id, retries=2, retry_delay_ms=1500,
                        )
                    attempts = 3 if case.is_retried else 1
                    self.assertEqual(receivers.count(_URL), attempts)
                    self.assertEqual(
                        [call.args for call in self.mock_sleep.call_args_list],
                        [(1.5,)] * (attempts - 1),
                    )
                    self.assertEqual(_messages(logs.records), [
                        *(
                            f"Notifier {who} attempt {n}/3 failed: {shown} — retrying in 1.5s"
                            for n in range(1, attempts)
                        ),
                        f"Notifier {who} failed after {attempts} attempt(s): {shown}",
                    ])
                    self.assertEqual(str(raised.exception), f"All notifiers failed: {who}")
                    # What the listener decides its backoff with.
                    self.assertIs(is_transient_failure(raised.exception), case.is_retried)
                    self._check_alert(case, kind, shown, attempts)

    def _check_alert(self, case: _Case, kind: str, shown: str, attempts: int) -> None:
        self.mock_alert.assert_called_once()
        alert = self.mock_alert.call_args.kwargs
        self.assertEqual(
            alert["subject"], f"[relayport] WebhookNotifier (ibkr) failed: {case.reason}",
        )
        instance = (
            "Suffix:      (none)\n" if kind == "env" else "Name:        Prod hook\nId:          n1\n"
        )
        body = re.sub(r"Time \(UTC\):  \S+", "Time (UTC):  <now>", alert["body"])
        self.assertEqual(body, (
            "Notifier:    WebhookNotifier\n"
            "Relay:       ibkr\n"
            f"{instance}"
            f"Destination: {_REDACTED_URL}\n"
            f"Attempts:    {attempts}\n"
            f"Failure:     {shown}\n"
            "Time (UTC):  <now>\n"
            "\n"
            "Trade payload is intentionally omitted (may contain account data).\n"
            "\n"
            "To diagnose, view logs on the droplet:\n"
            "  make logs S=relays\n"
            "or\n"
            "  ssh root@$DROPLET_IP "
            "\"cd /opt/relayport && docker compose logs --tail=200 relays\"\n"
        ))
        self.assertEqual(
            alert["key"], f"WebhookNotifier:ibkr:{'-' if kind == 'env' else 'n1'}",
        )

    def test_nothing_is_marked_or_queued(self) -> None:
        for case in _FAILURES:
            with self._case(case):
                with self.assertRaises(NotificationError):
                    _dispatch_through_the_listener(_relay([_stored_notifier()]))
                self.assertFalse(_is_marked(self.dedup_path))
                row = self._rows()["n1"]
                self.assertEqual(
                    (row["state"], row["last_error"], row["is_resent_by_engine"], row["payload"]),
                    ("failed", case.reason, 1, None),
                )


class TestSecretsOfAnEnvNotifier(_OutcomeTestCase):
    """The address and the header value of an env notifier, which nothing validates."""

    _SECRETS = ("bob", "PASSWORD", "PATHTOKEN", "QTOKEN", "HEADERTOKEN", _SECRET)

    def _fail(self, url: str) -> tuple[str, str, str]:
        """Fail a dispatch to *url*. Returns the error with its traceback, the log, the email."""
        self.mock_alert.reset_mock()
        with self.assertLogs(level="DEBUG") as logs, \
             self.assertRaises(NotificationError) as raised:
            notify(
                [_env_notifier(url, header_value="HEADERTOKEN")], _payload(),
                relay_id=_IBKR, retries=1,
            )
        [(_, failure)] = raised.exception.failures
        alert = self.mock_alert.call_args.kwargs
        formatter = logging.Formatter()
        return (
            "".join(traceback.format_exception(failure)),
            "\n".join(formatter.format(record) for record in logs.records),
            f"{alert['subject']}\n{alert['body']}",
        )

    def _check_no_secret(self, text: str) -> None:
        for secret in self._SECRETS:
            self.assertNotIn(secret, text)

    def test_refusal_shows_the_host_and_the_status_only(self) -> None:
        url = "https://bob:PASSWORD@example.com/hook/PATHTOKEN?token=QTOKEN"
        for status, phrase in ((403, "Forbidden"), (503, "Service Unavailable")):
            with patch(POST_TO_RECEIVER, return_value=_answer(status)):
                shown = self._fail(url)
            for place, text in zip(("exception", "log", "email"), shown, strict=True):
                with self.subTest(status=status, place=place):
                    self._check_no_secret(text)
                    self.assertIn(f"'{status} {phrase}' for url '{_REDACTED_URL}'", text)
                    # Why the receiver refused.
                    self.assertIn('x-request-id=req-1 — body: {"error":"no"}', text)

    def test_address_that_cannot_be_used_is_not_shown(self) -> None:
        """With the real request, which fails before anything is sent."""
        for url in (
            # A "/" that should be "%2F": the password is read as the port.
            "https://bob:PASSWORD/x@example.com/hook/PATHTOKEN?token=QTOKEN",
            "https://bob:PASSWORD@example.com:port/hook/PATHTOKEN?token=QTOKEN",
            "https://bob:PASSWORD@/hook/PATHTOKEN?token=QTOKEN",
            "bob:PASSWORD@example.com/hook/PATHTOKEN?token=QTOKEN",
            "example.com/hook/PATHTOKEN?token=QTOKEN",
        ):
            shown = self._fail(url)
            for place, text in zip(("exception", "log", "email"), shown, strict=True):
                with self.subTest(url=url, place=place):
                    self._check_no_secret(text)
            self.assertIn("Destination: <redacted>\n", shown[2])


class TestFailureNextToAWorkingNotifier(_OutcomeTestCase):
    def test_retried_failure_is_queued_any_other_is_given_up(self) -> None:
        for case in _FAILURES:
            with self._case(case) as receivers:
                _dispatch_through_the_listener(
                    _relay([_stored_notifier(), _stored_notifier("peer", _PEER_URL)]),
                )
                self.assertEqual((receivers.count(_URL), receivers.count(_PEER_URL)), (1, 1))
                self.assertTrue(_is_marked(self.dedup_path))
                rows = self._rows()
                self.assertEqual(rows["peer"]["state"], "delivered")
                row = rows["n1"]
                self.assertEqual(
                    (row["state"], row["last_error"], row["is_resent_by_engine"]),
                    ("retrying" if case.is_retried else "failed", case.reason, 0),
                )
                self.assertIs(row["payload"] is not None, case.is_retried)


class TestRetryWorker(_OutcomeTestCase):
    """A queued retry that fails again: scheduled once more, or given up."""

    def test_failed_retry(self) -> None:
        os.environ["DELIVERY_RETRY_DELAYS_S"] = "60,300"
        key = DeliveryKey(_IBKR, _payload().deliveryId, "n1")
        for case in _FAILURES:
            with self._case(case) as receivers:
                with connect_console_db() as conn:
                    OwnedNotifiers(conn, _OWNER).insert_notifier(_row())
                with connect_deliveries_db() as conn:
                    OwnedDeliveries(conn, _OWNER).record_send_outcome(
                        key, notifier_name="Prod hook", state="retrying", attempts=1,
                        error="HTTP 503", now=_NOW - 60, next_attempt_at=_NOW,
                        payload_json=_payload().model_dump_json(), has_debug_override=False,
                    )
                with self.assertLogs("deliveries.retries", level="INFO") as logs:
                    retry_due_deliveries(clock=lambda: _NOW)
                self.assertEqual(receivers.count(_URL), 1)
                row = self._rows()["n1"]
                self.assertEqual(row["last_error"], case.reason)
                if case.is_retried:
                    self.assertEqual(
                        (row["state"], row["next_attempt_at"]), ("retrying", _NOW + 300),
                    )
                    self.assertEqual(_messages(logs.records), [
                        f"Delivery {key.delivery_id}: retry 1/2 to notifier n1 failed "
                        f"({case.reason}) — next retry in 300s",
                    ])
                    self.mock_retry_alert.assert_not_called()
                else:
                    self.assertEqual((row["state"], row["payload"]), ("failed", None))
                    self.assertEqual(self.mock_retry_alert.call_args.kwargs["subject"], (
                        "[relayport] Prod hook (ibkr): delivery failed, no more retries — "
                        f"{case.reason}"
                    ))


class TestTestDelivery(_OutcomeTestCase):
    def test_reported_detail_and_log_line(self) -> None:
        for case in _FAILURES:
            with self._case(case) as receivers:
                with self.assertLogs("console.notifiers.delivery_tester", level="INFO") as logs:
                    result = send_test(record_from_row(_row()), "ibkr", _IBKR)
                self.assertEqual((result.ok, result.detail), (False, case.test_detail))
                self.assertEqual(_messages(logs.records), [case.test_log])
                self.assertEqual(receivers.count(_URL), 1)
                self.mock_alert.assert_not_called()


class TestStoredForm(unittest.TestCase):
    def test_what_is_stored_does_not_change(self) -> None:
        """A database written by an earlier build holds exactly these strings."""
        row = row_from_record(record_from_row(_row()))
        self.assertEqual(row.type, "webhook")
        self.assertEqual(
            row.settings_json, f'{{"url":"{_URL}","headerName":"X-Custom"}}',
        )
        self.assertEqual(
            row.secrets_json, f'{{"secret":"{_SECRET}","headerValue":"header-value"}}',
        )


def _relay(notifiers: list[BaseNotifier]) -> BrokerRelay:
    return BrokerRelay(
        id=_IBKR, broker="ibkr", name="ibkr", notifiers=notifiers,
        owner_id=_OWNER, records_deliveries=True,
    )


def _dispatch_through_the_listener(relay: BrokerRelay) -> None:
    """Run the listener's real dedup → notify → mark pass for one fill."""
    _reset()
    init_relays([relay])
    send_made_up_fills_and_mark(relay.id, [_fill()])


def _is_marked(dedup_path: Path) -> bool:
    with contextlib.closing(init_db(dedup_path)) as conn:
        return bool(get_processed_ids(conn, {"ibkr:TX1"}))


if __name__ == "__main__":
    unittest.main()
