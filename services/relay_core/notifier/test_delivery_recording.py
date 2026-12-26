"""Unit tests for notify() with delivery recording on (record_deliveries=True)."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch

from pydantic import BaseModel

from relay_core.deliveries.recorder import PausedNotifier, RetryNotQueuedError
from relay_core.deliveries.store import DeliveryKey, OwnedDeliveries, connect
from relay_core.encryption.stored_value import StoredValueError
from relay_core.notifier import (
    NotificationError,
    NotifierOwnerMismatchError,
    is_transient_failure,
    notify,
)
from relay_core.notifier.base import BaseNotifier, NotifierSendError
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.test_support import not_reached, rejected_with
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import BuySell, Trade

_IBKR = RelayId("ibkr")

_OWNER = OwnerId("a" * 32)
_OTHER_OWNER = OwnerId("b" * 32)


class _FakeNotifier(BaseNotifier):
    """A notifier that fails with the queued errors, then succeeds."""

    name = "fake"

    def __init__(
        self,
        notifier_id: str,
        *,
        errors: list[Exception] | None = None,
        name: str = "",
        owner_id: OwnerId | None = None,
    ) -> None:
        super().__init__(
            instance_label=notifier_id, display_name=name or f"Notifier {notifier_id}",
            owner_id=owner_id if owner_id is not None else _OWNER,
        )
        self._errors = list(errors or [])
        self.sent: list[BaseModel] = []

    @classmethod
    def from_env(cls, prefix: str = "", suffix: str = "") -> Self:
        raise NotImplementedError

    @staticmethod
    def required_env_vars() -> list[str]:
        return []

    @property
    def destination(self) -> str:
        return "https://example.com/…"

    def send(self, payload: BaseModel) -> None:
        self.sent.append(payload)
        if self._errors:
            raise self._errors.pop(0)


def _trade(order_id: str = "ORD1", exec_id: str = "TX1") -> Trade:
    return Trade(
        source="flex", symbol="AAPL", assetClass="equity", side=BuySell.SELL,
        volume=1.0, price=100.0, cost=100.0, fee=0.0, orderId=order_id,
        timestamp="2025-04-03T10:00:00", execIds=[exec_id], fillCount=1, raw={},
    )


def _payload(*trades: Trade, errors: list[str] | None = None) -> WebhookPayloadTrades:
    return WebhookPayloadTrades(
        broker="ibkr", relayId="ibkr",
        data=list(trades) if trades or errors else [_trade()],
        errors=errors or [],
    )


class _RecordingTestCase(unittest.TestCase):
    extra_env: dict[str, str] = {}  # noqa: RUF012 — read-only class-level test config

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        self.db_path = str(self.tmp_dir / "deliveries.sqlite")
        env_patcher = patch.dict(
            os.environ, {"DELIVERIES_DB_PATH": self.db_path, **self.extra_env},
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        if "DELIVERY_RETRY_DELAYS_S" not in self.extra_env:
            os.environ.pop("DELIVERY_RETRY_DELAYS_S", None)
        alert_patcher = patch("relay_core.notifier.send_alert")
        self.mock_alert = alert_patcher.start()
        self.addCleanup(alert_patcher.stop)
        audit_patcher = patch("relay_core.notifier.log_payload")
        audit_patcher.start()
        self.addCleanup(audit_patcher.stop)

    def _notify(
        self,
        notifiers: list[_FakeNotifier],
        payload: BaseModel,
        *,
        paused: list[PausedNotifier] | None = None,
        retries: int = 0,
    ) -> None:
        notify(
            list(notifiers), payload, retries=retries, retry_delay_ms=0,
            relay_id=_IBKR, owner_id=_OWNER, record_deliveries=True,
            paused_notifiers=paused or [],
        )

    def _rows(self) -> dict[str, dict[str, Any]]:
        """Deliveries db rows keyed by notifier id (tests use one delivery)."""
        with connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            return {
                row["notifier_id"]: dict(row)
                for row in conn.execute("SELECT * FROM deliveries")
            }


class TestRelayOfARecordedDelivery(_RecordingTestCase):
    def test_row_holds_the_relay_id_not_the_payloads_broker(self) -> None:
        """Two relays on one broker send payloads with the same ``broker`` field."""
        second_relay_on_ibkr = RelayId("3f9c2a7d")
        payload = WebhookPayloadTrades(
            broker="ibkr", relayId=second_relay_on_ibkr, data=[_trade()], errors=[],
        )
        notify(
            [_FakeNotifier("a")], payload, relay_id=second_relay_on_ibkr, owner_id=_OWNER,
            record_deliveries=True,
        )
        self.assertEqual(self._rows()["a"]["relay_id"], "3f9c2a7d")

    def test_row_belongs_to_the_owner_of_the_relay(self) -> None:
        self._notify([_FakeNotifier("a")], _payload())
        self.assertEqual(self._rows()["a"]["owner_id"], _OWNER)

    def test_same_delivery_by_a_second_relay_is_sent_and_recorded_again(self) -> None:
        """Two relays on one broker account send the same trades under one
        delivery id: the second must not be skipped as already delivered."""
        payload = _payload()
        self._notify([_FakeNotifier("a")], payload)
        second = _FakeNotifier("a")
        notify(
            [second], payload, relay_id=RelayId("3f9c2a7d"), owner_id=_OWNER,
            record_deliveries=True,
        )
        self.assertEqual(second.sent, [payload])
        with connect(self.db_path) as conn:
            relay_ids = {row[0] for row in conn.execute("SELECT relay_id FROM deliveries")}
        self.assertEqual(relay_ids, {"ibkr", "3f9c2a7d"})

    def test_recording_without_a_relay_id_is_refused_before_anything_is_sent(self) -> None:
        notifier = _FakeNotifier("a")
        with self.assertRaises(RuntimeError) as ctx:
            notify([notifier], _payload(), owner_id=_OWNER, record_deliveries=True)
        self.assertIn("relay id", str(ctx.exception))
        self.assertEqual(notifier.sent, [])
        self.assertEqual(self._rows(), {})


class TestNotifierOfAnotherOwner(_RecordingTestCase):
    """The last check before a payload leaves: notifier and relay have one owner."""

    def test_nothing_is_sent_to_anyone_and_nothing_is_recorded(self) -> None:
        mine = _FakeNotifier("mine")
        theirs = _FakeNotifier("theirs", owner_id=_OTHER_OWNER)
        with self.assertRaises(NotifierOwnerMismatchError) as ctx:
            self._notify([mine, theirs], _payload())
        self.assertEqual((mine.sent, theirs.sent), ([], []))
        self.assertEqual(self._rows(), {})
        self.assertIn("theirs", str(ctx.exception))

    def test_notifier_nobody_owns_is_refused_for_an_owned_relay(self) -> None:
        """A notifier built from env has no owner; a relay of the console has one."""
        from_env = _FakeNotifier("")
        from_env.owner_id = None
        with self.assertRaises(NotifierOwnerMismatchError):
            self._notify([from_env], _payload())
        self.assertEqual(from_env.sent, [])

    def test_owned_notifier_is_refused_when_the_caller_names_no_owner(self) -> None:
        notifier = _FakeNotifier("a")
        with self.assertRaises(NotifierOwnerMismatchError):
            notify([notifier], _payload(), relay_id=_IBKR)
        self.assertEqual(notifier.sent, [])

    def test_it_is_not_a_delivery_failure(self) -> None:
        """An engine that catches ``NotificationError`` must not treat it as one."""
        self.assertFalse(issubclass(NotifierOwnerMismatchError, NotificationError))


class TestRecordedOutcomes(_RecordingTestCase):
    def test_every_notifier_succeeds(self) -> None:
        a, b = _FakeNotifier("a"), _FakeNotifier("b")
        payload = _payload()
        self._notify([a, b], payload)

        rows = self._rows()
        self.assertEqual({k: r["state"] for k, r in rows.items()}, {"a": "delivered", "b": "delivered"})
        self.assertEqual(rows["a"]["delivery_id"], payload.deliveryId)
        self.assertEqual(rows["a"]["notifier_name"], "Notifier a")
        self.assertEqual(rows["a"]["relay_id"], "ibkr")
        self.assertEqual(rows["a"]["attempts"], 1)
        self.assertIsNone(rows["a"]["payload"])

    def test_in_call_retries_count_as_attempts(self) -> None:
        a = _FakeNotifier("a", errors=[rejected_with(503), rejected_with(503)])
        self._notify([a], _payload(), retries=2)
        row = self._rows()["a"]
        self.assertEqual((row["state"], row["attempts"]), ("delivered", 3))

    def test_every_notifier_fails_raises_and_queues_nothing(self) -> None:
        a = _FakeNotifier("a", errors=[rejected_with(503)])
        b = _FakeNotifier("b", errors=[not_reached("ConnectTimeout")])
        with self.assertRaises(NotificationError):
            self._notify([a, b], _payload())

        rows = self._rows()
        # failed, not retrying: nothing is marked, so the engine re-sends.
        self.assertEqual({k: r["state"] for k, r in rows.items()}, {"a": "failed", "b": "failed"})
        self.assertEqual(rows["a"]["last_error"], "HTTP 503")
        self.assertEqual(rows["b"]["last_error"], "ConnectTimeout")
        self.assertEqual(
            (rows["a"]["is_resent_by_engine"], rows["b"]["is_resent_by_engine"]), (1, 1),
        )
        self.assertIsNone(rows["a"]["payload"])
        self.assertIsNone(rows["a"]["next_attempt_at"])

    def test_single_notifier_failure_behaves_as_without_recording(self) -> None:
        a = _FakeNotifier("a", errors=[rejected_with(503)])
        with self.assertRaises(NotificationError):
            self._notify([a], _payload())
        self.assertEqual(self._rows()["a"]["state"], "failed")

    def test_partial_failure_queues_the_failed_notifier_and_returns(self) -> None:
        a = _FakeNotifier("a")
        b = _FakeNotifier("b", errors=[rejected_with(503)])
        payload = _payload()
        self._notify([a, b], payload)  # returns: the caller marks the fills

        rows = self._rows()
        self.assertEqual(rows["a"]["state"], "delivered")
        self.assertEqual(rows["b"]["state"], "retrying")
        self.assertEqual(rows["b"]["last_error"], "HTTP 503")
        self.assertEqual(rows["b"]["retry_count"], 0)
        # First retry after the first configured delay (60 s by default).
        self.assertEqual(rows["b"]["next_attempt_at"] - rows["b"]["updated_at"], 60)
        with connect(self.db_path) as conn:
            stored = OwnedDeliveries(conn, _OWNER).get_retry_payload(
                DeliveryKey(relay_id=_IBKR, delivery_id=payload.deliveryId, notifier_id="b"),
            )
        self.assertEqual(stored, payload.model_dump_json())
        self.mock_alert.assert_called_once()

    def test_partial_failure_order_does_not_matter(self) -> None:
        a = _FakeNotifier("a", errors=[rejected_with(500)])
        b = _FakeNotifier("b")
        self._notify([a, b], _payload())
        rows = self._rows()
        self.assertEqual((rows["a"]["state"], rows["b"]["state"]), ("retrying", "delivered"))

    def test_partial_failure_with_a_rejected_payload_is_not_queued(self) -> None:
        a = _FakeNotifier("a")
        b = _FakeNotifier("b", errors=[rejected_with(400)])
        self._notify([a, b], _payload())
        row = self._rows()["b"]
        self.assertEqual((row["state"], row["last_error"]), ("failed", "HTTP 400"))
        # The fills are marked: nobody sends this notifier the payload again.
        self.assertEqual(row["is_resent_by_engine"], 0)
        self.assertIsNone(row["payload"])

    def test_retry_queued_for_the_debug_inbox_says_so(self) -> None:
        a = _FakeNotifier("a")
        b = _FakeNotifier("b", errors=[rejected_with(503)])
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "local-dev"}):
            self._notify([a, b], _payload())
        row = self._rows()["b"]
        self.assertEqual((row["state"], row["has_debug_override"]), ("retrying", 1))

    def test_retry_queued_for_the_real_destination_says_so(self) -> None:
        a = _FakeNotifier("a")
        b = _FakeNotifier("b", errors=[rejected_with(503)])
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": ""}):
            self._notify([a, b], _payload())
        row = self._rows()["b"]
        self.assertEqual((row["state"], row["has_debug_override"]), ("retrying", 0))

    def test_stored_error_never_holds_the_exception_message(self) -> None:
        a = _FakeNotifier("a")
        b = _FakeNotifier(
            "b", errors=[not_reached()],
        )
        self._notify([a, b], _payload())
        self.assertEqual(self._rows()["b"]["last_error"], "ConnectError")


class TestRetriesTurnedOff(_RecordingTestCase):
    extra_env = {"DELIVERY_RETRY_DELAYS_S": "none"}  # noqa: RUF012

    def test_partial_failure_is_recorded_as_failed(self) -> None:
        a = _FakeNotifier("a")
        b = _FakeNotifier("b", errors=[rejected_with(503)])
        self._notify([a, b], _payload())
        row = self._rows()["b"]
        self.assertEqual((row["state"], row["is_resent_by_engine"]), ("failed", 0))
        self.assertIsNone(row["payload"])


class TestFailureSaysWhetherToRetry(_RecordingTestCase):
    """Trying again at once and trying again later are two separate answers."""

    def _failure(self, *, now: bool, later: bool) -> NotifierSendError:
        return NotifierSendError(
            "over the quota", reason="Over the quota", test_detail="Over the quota",
            was_rejected=True, can_retry_now=now, can_retry_later=later,
        )

    def test_each_flag_decides_its_own_retry(self) -> None:
        for now, later, attempts, state in (
            (True, False, 3, "failed"),
            (False, True, 1, "retrying"),
        ):
            with self.subTest(now=now, later=later):
                payload = _payload(_trade(order_id=f"{now}-{later}"))
                failing = _FakeNotifier(
                    f"{now}-{later}", errors=[self._failure(now=now, later=later)] * 3,
                )
                self._notify([_FakeNotifier("a"), failing], payload, retries=2)
                self.assertEqual(len(failing.sent), attempts)
                row = self._rows()[failing.instance_label]
                self.assertEqual((row["state"], row["last_error"]), (state, "Over the quota"))

    def test_the_listener_backoff_follows_later(self) -> None:
        for now, later in ((True, False), (False, True)):
            with self.subTest(now=now, later=later):
                failure = self._failure(now=now, later=later)
                self.assertIs(
                    is_transient_failure(NotificationError([("N", failure)])), later,
                )


class TestSameDeliverySentAgain(_RecordingTestCase):
    """The engine re-sends a delivery whose fills were left unmarked."""

    def test_notifier_that_has_the_delivery_is_not_sent_it_again(self) -> None:
        payload = _payload()
        first_a = _FakeNotifier("a")
        first_b = _FakeNotifier("b", errors=[rejected_with(503)])
        with patch("relay_core.notifier.can_retry_later", return_value=False):
            self._notify([first_a, first_b], payload)  # a delivered, b failed

        a, b = _FakeNotifier("a"), _FakeNotifier("b")
        self._notify([a, b], payload)

        self.assertEqual(a.sent, [])
        self.assertEqual(len(b.sent), 1)
        rows = self._rows()
        self.assertEqual((rows["a"]["state"], rows["a"]["attempts"]), ("delivered", 1))
        self.assertEqual((rows["b"]["state"], rows["b"]["attempts"]), ("delivered", 2))

    def test_notifier_with_a_queued_retry_is_left_to_the_retry_worker(self) -> None:
        payload = _payload()
        self._notify([_FakeNotifier("a"), _FakeNotifier("b", errors=[rejected_with(503)])], payload)

        a, b = _FakeNotifier("a"), _FakeNotifier("b")
        self._notify([a, b], payload)  # returns normally: nothing left to send

        self.assertEqual((a.sent, b.sent), ([], []))
        self.assertEqual(self._rows()["b"]["state"], "retrying")

    def test_after_every_notifier_failed_all_are_sent_again(self) -> None:
        payload = _payload()
        with self.assertRaises(NotificationError):
            self._notify(
                [_FakeNotifier("a", errors=[rejected_with(503)]),
                 _FakeNotifier("b", errors=[rejected_with(503)])],
                payload,
            )

        a, b = _FakeNotifier("a"), _FakeNotifier("b")
        self._notify([a, b], payload)

        self.assertEqual((len(a.sent), len(b.sent)), (1, 1))
        rows = self._rows()
        self.assertEqual((rows["a"]["state"], rows["a"]["attempts"]), ("delivered", 2))
        self.assertIsNone(rows["a"]["last_error"])

    def test_a_different_delivery_is_sent_to_everyone(self) -> None:
        self._notify([_FakeNotifier("a")], _payload(_trade("ORD1", "TX1")))
        a = _FakeNotifier("a")
        self._notify([a], _payload(_trade("ORD2", "TX2")))
        self.assertEqual(len(a.sent), 1)

    def test_errors_only_payload_is_always_sent(self) -> None:
        """Its id hashes the error text, which can legitimately repeat."""
        payload = _payload(errors=["Fill skipped: bad timestamp"])
        self._notify([_FakeNotifier("a")], payload)
        a = _FakeNotifier("a")
        self._notify([a], payload)
        self.assertEqual(len(a.sent), 1)
        self.assertEqual(self._rows()["a"]["attempts"], 2)


class TestPausedNotifiers(_RecordingTestCase):
    def test_paused_notifier_gets_a_skipped_row_and_is_never_sent(self) -> None:
        a = _FakeNotifier("a")
        self._notify([a], _payload(), paused=[PausedNotifier(id="p", name="Sheet")])
        rows = self._rows()
        self.assertEqual(rows["a"]["state"], "delivered")
        self.assertEqual(rows["p"]["state"], "skipped")
        self.assertEqual(rows["p"]["notifier_name"], "Sheet")
        self.assertEqual(rows["p"]["attempts"], 0)
        self.assertIsNone(rows["p"]["payload"])

    def test_skipped_row_is_written_when_no_notifier_is_active(self) -> None:
        self._notify([], _payload(), paused=[PausedNotifier(id="p", name="Sheet")])
        self.assertEqual({k: r["state"] for k, r in self._rows().items()}, {"p": "skipped"})

    def test_reenabled_notifier_is_sent_a_delivery_it_skipped(self) -> None:
        """Only reachable when the fills stayed unmarked (every active one failed)."""
        payload = _payload()
        with self.assertRaises(NotificationError):
            self._notify(
                [_FakeNotifier("a", errors=[rejected_with(503)])], payload,
                paused=[PausedNotifier(id="p", name="Sheet")],
            )
        p = _FakeNotifier("p", name="Sheet")
        self._notify([_FakeNotifier("a"), p], payload)
        self.assertEqual(len(p.sent), 1)
        self.assertEqual(self._rows()["p"]["state"], "delivered")


class TestDeliveriesDbProblems(_RecordingTestCase):
    def _break_deliveries_db(self) -> None:
        """Point the deliveries db at a path under a regular file: it cannot be opened."""
        blocker = self.tmp_dir / "not-a-directory"
        blocker.write_text("x")
        os.environ["DELIVERIES_DB_PATH"] = str(blocker / "deliveries.db")

    def test_unavailable_deliveries_db_does_not_stop_a_full_delivery(self) -> None:
        self._break_deliveries_db()
        a, b = _FakeNotifier("a"), _FakeNotifier("b")
        self._notify([a, b], _payload())
        self.assertEqual((len(a.sent), len(b.sent)), (1, 1))

    def test_unavailable_deliveries_db_keeps_the_all_failed_contract(self) -> None:
        self._break_deliveries_db()
        with self.assertRaises(NotificationError):
            self._notify([_FakeNotifier("a", errors=[rejected_with(503)])], _payload())

    def test_unavailable_deliveries_db_refuses_a_partial_delivery(self) -> None:
        """A retry that cannot be stored is owed by nobody: do not mark."""
        self._break_deliveries_db()
        with self.assertRaisesRegex(RetryNotQueuedError, "unavailable"):
            self._notify(
                [_FakeNotifier("a"), _FakeNotifier("b", errors=[rejected_with(503)])], _payload(),
            )

    def test_retry_that_cannot_be_written_raises_and_keeps_the_delivered_row(self) -> None:
        def failing_for_retrying(*args: Any, **kwargs: Any) -> None:
            if kwargs["state"] == "retrying":
                raise sqlite3.OperationalError("database or disk is full")
            record_send_outcome(*args, **kwargs)

        record_send_outcome = OwnedDeliveries.record_send_outcome
        with patch.object(OwnedDeliveries, "record_send_outcome", failing_for_retrying), \
             self.assertRaisesRegex(RetryNotQueuedError, "cannot queue the retry"):
            self._notify(
                [_FakeNotifier("a"), _FakeNotifier("b", errors=[rejected_with(503)])], _payload(),
            )
        # "a" is recorded, so the engine's re-send will not send it again.
        self.assertEqual({k: r["state"] for k, r in self._rows().items()}, {"a": "delivered"})

    def test_retry_that_cannot_be_encrypted_raises(self) -> None:
        """The fills must stay unmarked, as when the row cannot be written."""
        with patch(
            "relay_core.deliveries.store.encrypt_value",
            side_effect=StoredValueError("it cannot be encrypted"),
        ), self.assertRaisesRegex(RetryNotQueuedError, "cannot queue the retry"):
            self._notify(
                [_FakeNotifier("a"), _FakeNotifier("b", errors=[rejected_with(503)])], _payload(),
            )

    def test_delivered_row_that_cannot_be_written_does_not_fail_the_delivery(self) -> None:
        with patch.object(
            OwnedDeliveries, "record_send_outcome",
            side_effect=sqlite3.OperationalError("locked"),
        ):
            self._notify([_FakeNotifier("a")], _payload())

    def test_only_a_trades_payload_can_be_recorded(self) -> None:
        class _Other(BaseModel):
            symbol: str

        with self.assertRaisesRegex(RuntimeError, "deliveryId"):
            self._notify([_FakeNotifier("a")], _Other(symbol="AAPL"))


class TestRecordingOff(_RecordingTestCase):
    def test_deliveries_db_is_not_touched(self) -> None:
        a = _FakeNotifier("a")
        b = _FakeNotifier("b", errors=[rejected_with(503)])
        # Partial success, as with the web console off.
        notify([a, b], _payload(), relay_id=_IBKR, owner_id=_OWNER)
        self.assertFalse(Path(self.db_path).exists())
