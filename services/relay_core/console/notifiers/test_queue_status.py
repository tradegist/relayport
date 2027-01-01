"""What the trade queue knows about a notifier, whatever its type.

No type of the product is needed for that: the record is a webhook's, built
here as the queued notifier of the queue's own tests. What the API answers
with it is tested with the Google Sheet notifiers.
"""

import dataclasses
import sqlite3
import unittest
from typing import Any
from unittest.mock import patch

from relay_core.console.notifiers.queue_status import (
    TradeQueueStatus,
    read_queue_statuses_sync,
    to_notifier_pause,
)
from relay_core.console_db.notifiers import RelayPortPause
from relay_core.deliveries.store import connect
from relay_core.deliveries.trade_queue.code_error import CodeErrorDetail
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue
from relay_core.deliveries.trade_queue.test_support import (
    DAY_S,
    NOW,
    OTHER_OWNER,
    OWNER,
    QueueTestCase,
    RecordingQueuedNotifier,
    make_trades,
)
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.notifier.webhook.settings import WebhookSecrets, WebhookSettings
from relay_core.owner_id import OwnerId

_MODULE = "relay_core.console.notifiers.queue_status"
_BEFORE = "2026-01-01T00:00:00Z"


def _make_record(**overrides: Any) -> WebhookRecord:
    base = WebhookRecord(
        id="q1", owner_id=OWNER, name="Queued", enabled=True, relays=None,
        settings=WebhookSettings(url="https://example.com/hook"),
        secrets=WebhookSecrets(secret="test-secret-0123456789"),
        created_at=_BEFORE, updated_at=_BEFORE, turned_on_at=_BEFORE, relayport_pause=None,
    )
    return dataclasses.replace(base, **overrides)


class TestReadQueueStatuses(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch(f"{_MODULE}.time.time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _read(
        self, notifier: RecordingQueuedNotifier, record: WebhookRecord | None = None,
    ) -> TradeQueueStatus:
        with patch(f"{_MODULE}.build_notifier", return_value=notifier):
            return read_queue_statuses_sync(OWNER, [record or _make_record()])["q1"]

    def _fail_in_code(self, owner_id: OwnerId = OWNER) -> None:
        with connect() as conn:
            queue = OwnedTradeQueue(conn, owner_id)
            queue.record_code_error("q1", CodeErrorDetail(
                what_failed="The code failed", message="TypeError", line=3, stack=(),
            ), try_round=0, now=NOW)

    def _fail_for_days(self, days: int) -> None:
        with connect() as conn:
            queue = OwnedTradeQueue(conn, OWNER)
            queue.record_counted_failure("q1", try_round=0, now=NOW - days * DAY_S)
            queue.record_counted_failure("q1", try_round=0, now=NOW)
            queue.set_pause_warning_due_since("q1", NOW)

    def test_notifier_of_any_type_that_uses_the_queue_has_a_status(self) -> None:
        notifier = RecordingQueuedNotifier()
        key = self.queue(notifier, make_trades(3))
        with connect() as conn:
            OwnedTradeQueue(conn, OWNER).record_failure(
                key, error="HTTP 503", owner_detail="It is down", next_attempt_at=NOW + 60,
                try_round=0, now=NOW,
            )
        status = self._read(notifier)
        self.assertEqual(status.waiting_trade_count, 3)
        self.assertIsNotNone(status.last_problem)
        self.assertEqual(status.last_problem and status.last_problem.message, "It is down")

    def test_notifier_that_does_not_use_the_queue_has_none(self) -> None:
        with patch(f"{_MODULE}.connect_deliveries_db") as open_db:
            self.assertEqual(read_queue_statuses_sync(OWNER, [_make_record()]), {})
        open_db.assert_not_called()

    def test_code_error_is_shown_only_while_the_notifier_saves_it(self) -> None:
        self._fail_in_code()
        shown = self._read(RecordingQueuedNotifier()).last_code_error
        self.assertEqual(shown and (shown.message, shown.line), ("TypeError", 3))
        self.assertIsNone(
            self._read(RecordingQueuedNotifier(saves_last_code_error=False)).last_code_error,
        )

    def test_code_error_from_before_it_was_turned_on_is_left_out(self) -> None:
        self._fail_in_code()
        # A second after NOW.
        record = _make_record(turned_on_at="2027-01-15T08:00:01Z")
        self.assertIsNone(self._read(RecordingQueuedNotifier(), record).last_code_error)

    def test_rows_of_another_owner_are_not_read(self) -> None:
        self._fail_in_code(OTHER_OWNER)
        self.queue(RecordingQueuedNotifier(owner_id=OTHER_OWNER), make_trades(2))
        status = self._read(RecordingQueuedNotifier())
        self.assertEqual((status.last_code_error, status.waiting_trade_count), (None, 0))

    def test_time_of_the_pause_follows_the_days_of_the_notifier(self) -> None:
        self._fail_for_days(6)
        self.assertEqual(
            self._read(RecordingQueuedNotifier(keep_unsent_days=7)).pauses_at,
            "2027-01-16T08:00:00Z",
        )
        self.assertIsNone(self._read(RecordingQueuedNotifier(keep_unsent_days=30)).pauses_at)

    def test_paused_notifier_is_not_said_to_be_paused_later(self) -> None:
        self._fail_for_days(6)
        self.assertIsNone(
            self._read(RecordingQueuedNotifier(), _make_record(enabled=False)).pauses_at,
        )

    def test_nothing_is_said_when_the_deliveries_db_cannot_be_read(self) -> None:
        with patch(
            f"{_MODULE}.build_notifier", return_value=RecordingQueuedNotifier(),
        ), patch(f"{_MODULE}.connect_deliveries_db", side_effect=sqlite3.OperationalError("locked")):
            self.assertEqual(read_queue_statuses_sync(OWNER, [_make_record()]), {})


class TestToNotifierPause(unittest.TestCase):
    def test_pause_by_relayport_is_told_with_its_days(self) -> None:
        pause = to_notifier_pause(RelayPortPause(paused_at=_BEFORE, after_days=7))
        self.assertEqual(pause and (pause.at, pause.afterDays), (_BEFORE, 7))
        self.assertIsNone(to_notifier_pause(None))
