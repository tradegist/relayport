"""Unit tests for the deliveries db store."""

import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from typing import cast

from relay_core.deliveries.store import (
    RECENT_NOT_DELIVERED_WINDOW_S,
    DeliveryKey,
    SentDeliveryState,
    connect,
    count_deliveries_by_notifier,
    get_delivery_states,
    list_due_retries,
    prune,
    record_retry_outcome,
    record_send_outcome,
    record_skipped,
)
from relay_core.relay_id import RelayId

_IBKR = RelayId("ibkr")

_NOW = 1_800_000_000
_KEY = DeliveryKey(delivery_id="d1", notifier_id="n1")


class _StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "config" / "deliveries.db")
        context = connect(self.db_path)
        self.conn = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def _row(self, key: DeliveryKey = _KEY) -> dict[str, object]:
        self.conn.row_factory = sqlite3.Row
        try:
            row = self.conn.execute(
                "SELECT * FROM deliveries WHERE delivery_id = ? AND notifier_id = ?",
                (key.delivery_id, key.notifier_id),
            ).fetchone()
        finally:
            self.conn.row_factory = None
        return dict(row)

    def _record(
        self,
        key: DeliveryKey = _KEY,
        *,
        state: str = "delivered",
        attempts: int = 1,
        error: str | None = None,
        now: int = _NOW,
        next_attempt_at: int | None = None,
        is_resent_by_engine: bool = False,
        has_debug_override: bool = False,
    ) -> None:
        retrying = state == "retrying"
        record_send_outcome(
            self.conn, key, notifier_name="Prod hook", relay_id=_IBKR,
            state=cast(SentDeliveryState, state),
            attempts=attempts, error=error, now=now,
            payload_json='{"p":1}' if retrying else None,
            next_attempt_at=(next_attempt_at or now + 60) if retrying else None,
            is_resent_by_engine=is_resent_by_engine,
            has_debug_override=has_debug_override,
        )


class TestInitDb(_StoreTestCase):
    def test_file_is_owner_only(self) -> None:
        mode = stat.S_IMODE(Path(self.db_path).stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_db_created_before_a_column_existed_is_migrated(self) -> None:
        path = str(Path(self.db_path).parent / "older.db")
        older = sqlite3.connect(path)
        older.execute(
            "CREATE TABLE deliveries (delivery_id TEXT NOT NULL, notifier_id TEXT NOT NULL,"
            " notifier_name TEXT NOT NULL, relay TEXT NOT NULL, state TEXT NOT NULL,"
            " attempts INTEGER NOT NULL, retry_count INTEGER NOT NULL, last_error TEXT,"
            " payload TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,"
            " next_attempt_at INTEGER, PRIMARY KEY (delivery_id, notifier_id))"
        )
        older.execute(
            "INSERT INTO deliveries VALUES ('d0', 'n1', 'n', 'ibkr', 'failed', 1, 0,"
            " 'HTTP 400', NULL, ?, ?, NULL)", (_NOW, _NOW),
        )
        older.commit()
        older.close()

        with connect(path) as conn:
            record_send_outcome(
                conn, DeliveryKey("d1", "n1"), notifier_name="n", relay_id=_IBKR,
                state="failed", attempts=1, error="HTTP 503", now=_NOW, is_resent_by_engine=True,
            )
            counts = count_deliveries_by_notifier(conn, _NOW)["n1"]
        # The old row counts as given up on; the new one is left to the engine.
        self.assertEqual(counts.recent_not_delivered_count, 1)
        with connect(path) as conn:  # a second open finds nothing to migrate
            self.assertEqual(len(get_delivery_states(conn, "d0")), 1)
            old_row = conn.execute(
                "SELECT has_debug_override FROM deliveries WHERE delivery_id = 'd0'",
            ).fetchone()
        self.assertEqual(old_row, (0,))

    def test_reopening_keeps_rows(self) -> None:
        self._record()
        with connect(self.db_path) as other:
            self.assertEqual(get_delivery_states(other, "d1"), {"n1": "delivered"})


class TestRecordSendOutcome(_StoreTestCase):
    def test_delivered_row(self) -> None:
        self._record(attempts=2)
        row = self._row()
        self.assertEqual(row["state"], "delivered")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["notifier_name"], "Prod hook")
        self.assertEqual(row["relay"], "ibkr")
        self.assertIsNone(row["payload"])
        self.assertIsNone(row["next_attempt_at"])
        self.assertEqual((row["created_at"], row["updated_at"]), (_NOW, _NOW))

    def test_retrying_row_keeps_payload_and_next_attempt(self) -> None:
        self._record(state="retrying", error="HTTP 503", next_attempt_at=_NOW + 60)
        row = self._row()
        self.assertEqual(row["state"], "retrying")
        self.assertEqual(row["payload"], '{"p":1}')
        self.assertEqual(row["next_attempt_at"], _NOW + 60)
        self.assertEqual(row["last_error"], "HTTP 503")

    def test_same_delivery_sent_again_adds_attempts_and_replaces_state(self) -> None:
        self._record(state="failed", attempts=2, error="HTTP 500")
        self._record(state="delivered", attempts=1, now=_NOW + 600)
        row = self._row()
        self.assertEqual(row["state"], "delivered")
        self.assertEqual(row["attempts"], 3)
        self.assertIsNone(row["last_error"])
        self.assertEqual(row["created_at"], _NOW)
        self.assertEqual(row["updated_at"], _NOW + 600)

    def test_retrying_without_payload_is_refused(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "retrying delivery needs"):
            record_send_outcome(
                self.conn, _KEY, notifier_name="n", relay_id=_IBKR,
                state="retrying", attempts=1, error="HTTP 503", now=_NOW,
            )

    def test_payload_on_a_final_state_is_refused(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "no other state"):
            record_send_outcome(
                self.conn, _KEY, notifier_name="n", relay_id=_IBKR,
                state="delivered", attempts=1, error=None, now=_NOW,
                payload_json="{}", next_attempt_at=_NOW,
            )

    def test_only_a_failed_delivery_can_be_left_to_the_engine(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Only a failed delivery"):
            self._record(state="delivered", is_resent_by_engine=True)

    def test_only_a_retrying_delivery_records_has_debug_override(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Only a retrying delivery"):
            self._record(state="delivered", has_debug_override=True)

    def test_engine_resend_clears_has_debug_override(self) -> None:
        self._record(state="retrying", error="HTTP 503", has_debug_override=True)
        self._record(state="delivered", now=_NOW + 600)
        self.assertEqual(self._row()["has_debug_override"], 0)

    def test_rows_of_one_delivery_are_per_notifier(self) -> None:
        self._record()
        self._record(DeliveryKey("d1", "n2"), state="failed", error="HTTP 400")
        self._record(DeliveryKey("d2", "n1"), state="failed", error="HTTP 400")
        self.assertEqual(
            get_delivery_states(self.conn, "d1"), {"n1": "delivered", "n2": "failed"},
        )


class TestRecordSkipped(_StoreTestCase):
    def test_skipped_row_has_no_attempt(self) -> None:
        record_skipped(self.conn, _KEY, notifier_name="Sheet", relay_id=_IBKR, now=_NOW)
        row = self._row()
        self.assertEqual(row["state"], "skipped")
        self.assertEqual(row["attempts"], 0)
        self.assertIsNone(row["payload"])

    def test_does_not_overwrite_an_existing_outcome(self) -> None:
        self._record(state="delivered")
        record_skipped(self.conn, _KEY, notifier_name="Sheet", relay_id=_IBKR, now=_NOW + 5)
        self.assertEqual(self._row()["state"], "delivered")


class TestRetries(_StoreTestCase):
    def test_only_due_retrying_rows_are_listed_oldest_first(self) -> None:
        self._record(DeliveryKey("late", "n1"), state="retrying", now=_NOW + 10,
                     next_attempt_at=_NOW + 50)
        self._record(DeliveryKey("early", "n1"), state="retrying", now=_NOW,
                     next_attempt_at=_NOW + 60)
        self._record(DeliveryKey("future", "n1"), state="retrying", now=_NOW,
                     next_attempt_at=_NOW + 3600)
        self._record(DeliveryKey("done", "n1"), state="delivered")
        self._record(DeliveryKey("lost", "n1"), state="failed", error="HTTP 400")

        due = list_due_retries(self.conn, _NOW + 60)
        self.assertEqual([d.key.delivery_id for d in due], ["early", "late"])
        self.assertEqual(due[0].payload_json, '{"p":1}')
        self.assertEqual(due[0].retry_count, 0)
        self.assertEqual(due[0].relay_id, _IBKR)
        self.assertEqual(due[0].notifier_name, "Prod hook")
        self.assertFalse(due[0].has_debug_override)

    def test_due_retry_says_whether_it_was_queued_for_the_debug_inbox(self) -> None:
        self._record(state="retrying", error="HTTP 503", has_debug_override=True)
        [due] = list_due_retries(self.conn, _NOW + 60)
        self.assertTrue(due.has_debug_override)

    def test_failed_retry_is_rescheduled_and_keeps_the_payload(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        updated = record_retry_outcome(
            self.conn, _KEY, state="retrying", was_sent=True, error="ConnectTimeout",
            now=_NOW + 60, next_attempt_at=_NOW + 360,
        )
        self.assertTrue(updated)
        row = self._row()
        self.assertEqual(row["state"], "retrying")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["retry_count"], 1)
        self.assertEqual(row["last_error"], "ConnectTimeout")
        self.assertEqual(row["payload"], '{"p":1}')
        self.assertEqual(row["next_attempt_at"], _NOW + 360)

    def test_successful_retry_drops_the_payload(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        record_retry_outcome(
            self.conn, _KEY, state="delivered", was_sent=True, error=None, now=_NOW + 60,
        )
        row = self._row()
        self.assertEqual(row["state"], "delivered")
        self.assertEqual(row["attempts"], 2)
        self.assertIsNone(row["payload"])
        self.assertIsNone(row["next_attempt_at"])
        # The error that caused the retries stays readable.
        self.assertEqual(row["last_error"], "HTTP 503")
        self.assertEqual(list_due_retries(self.conn, _NOW + 10_000), [])

    def test_abandoned_retry_drops_the_payload(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        record_retry_outcome(
            self.conn, _KEY, state="failed", was_sent=True, error="HTTP 502", now=_NOW + 60,
        )
        row = self._row()
        self.assertEqual((row["state"], row["last_error"]), ("failed", "HTTP 502"))
        self.assertIsNone(row["payload"])

    def test_resolving_without_sending_does_not_count_an_attempt(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        record_retry_outcome(
            self.conn, _KEY, state="skipped", was_sent=False, error=None, now=_NOW + 60,
        )
        row = self._row()
        self.assertEqual(row["state"], "skipped")
        self.assertEqual((row["attempts"], row["retry_count"]), (1, 0))
        self.assertIsNone(row["payload"])

    def test_row_no_longer_retrying_is_left_alone(self) -> None:
        self._record(state="delivered")
        updated = record_retry_outcome(
            self.conn, _KEY, state="failed", was_sent=True, error="HTTP 500", now=_NOW + 60,
        )
        self.assertFalse(updated)
        self.assertEqual(self._row()["state"], "delivered")

    def test_engine_resend_restarts_the_retry_schedule(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        record_retry_outcome(
            self.conn, _KEY, state="retrying", was_sent=True, error="HTTP 503",
            now=_NOW + 60, next_attempt_at=_NOW + 360,
        )
        self._record(state="retrying", error="HTTP 500", now=_NOW + 100)
        self.assertEqual(self._row()["retry_count"], 0)

    def test_retrying_outcome_without_next_attempt_is_refused(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        with self.assertRaisesRegex(RuntimeError, "next attempt time"):
            record_retry_outcome(
                self.conn, _KEY, state="retrying", was_sent=True, error="x", now=_NOW,
            )


class TestCountByNotifier(_StoreTestCase):
    def test_empty_db(self) -> None:
        self.assertEqual(count_deliveries_by_notifier(self.conn, _NOW), {})

    def test_last_state_is_the_most_recently_updated_row(self) -> None:
        self._record(DeliveryKey("d1", "n1"), state="failed", error="HTTP 500", now=_NOW - 100)
        self._record(DeliveryKey("d2", "n1"), state="delivered", now=_NOW - 10)
        counts = count_deliveries_by_notifier(self.conn, _NOW)["n1"]
        self.assertEqual((counts.last_state, counts.last_at), ("delivered", _NOW - 10))
        self.assertEqual(counts.retrying_count, 0)
        self.assertEqual(counts.recent_not_delivered_count, 1)

    def test_counts_retrying_and_only_recent_failures(self) -> None:
        old = _NOW - RECENT_NOT_DELIVERED_WINDOW_S - 1
        self._record(DeliveryKey("d1", "n1"), state="failed", error="HTTP 500", now=old)
        self._record(DeliveryKey("d2", "n1"), state="failed", error="HTTP 500", now=_NOW - 5)
        self._record(DeliveryKey("d3", "n1"), state="retrying", now=_NOW - 3)
        self._record(DeliveryKey("d4", "n1"), state="retrying", now=_NOW - 2)
        self._record(DeliveryKey("d5", "n2"), state="delivered", now=_NOW - 1)
        counts = count_deliveries_by_notifier(self.conn, _NOW)
        self.assertEqual(counts["n1"].retrying_count, 2)
        self.assertEqual(counts["n1"].recent_not_delivered_count, 1)
        self.assertEqual(counts["n1"].last_state, "retrying")
        self.assertEqual(counts["n2"].retrying_count, 0)
        self.assertEqual(counts["n2"].recent_not_delivered_count, 0)

    def test_failure_resent_by_the_engine_is_not_counted_as_not_delivered(self) -> None:
        """Its trades may be delivered later under another delivery id."""
        self._record(DeliveryKey("d1", "n1"), state="failed", error="HTTP 503",
                     now=_NOW - 5, is_resent_by_engine=True)
        counts = count_deliveries_by_notifier(self.conn, _NOW)["n1"]
        self.assertEqual(counts.last_state, "failed")
        self.assertEqual(counts.recent_not_delivered_count, 0)

    def test_engine_resend_that_ends_up_abandoned_is_counted(self) -> None:
        self._record(state="failed", error="HTTP 503", now=_NOW - 50, is_resent_by_engine=True)
        self._record(state="failed", error="HTTP 400", now=_NOW - 5)
        counts = count_deliveries_by_notifier(self.conn, _NOW)["n1"]
        self.assertEqual(counts.recent_not_delivered_count, 1)

    def test_skipped_rows_do_not_count_as_the_last_delivery(self) -> None:
        self._record(DeliveryKey("d1", "n1"), state="delivered", now=_NOW - 100)
        record_skipped(
            self.conn, DeliveryKey("d2", "n1"), notifier_name="n", relay_id=_IBKR, now=_NOW - 1,
        )
        record_skipped(
            self.conn, DeliveryKey("d2", "n2"), notifier_name="n", relay_id=_IBKR, now=_NOW - 1,
        )
        counts = count_deliveries_by_notifier(self.conn, _NOW)
        self.assertEqual((counts["n1"].last_state, counts["n1"].last_at), ("delivered", _NOW - 100))
        self.assertEqual((counts["n2"].last_state, counts["n2"].last_at), (None, None))


class TestPrune(_StoreTestCase):
    def test_deletes_old_rows_but_never_a_retrying_one(self) -> None:
        old = _NOW - 31 * 86400
        self._record(DeliveryKey("old-done", "n1"), state="delivered", now=old)
        self._record(DeliveryKey("old-failed", "n1"), state="failed", error="x", now=old)
        self._record(DeliveryKey("old-retrying", "n1"), state="retrying", now=old)
        self._record(DeliveryKey("recent", "n1"), state="delivered", now=_NOW - 86400)

        deleted = prune(self.conn, days=30, now=_NOW)

        self.assertEqual(deleted, 2)
        remaining = {
            row[0] for row in self.conn.execute("SELECT delivery_id FROM deliveries")
        }
        self.assertEqual(remaining, {"old-retrying", "recent"})
