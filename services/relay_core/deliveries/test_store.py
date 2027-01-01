"""Unit tests for the deliveries db store."""

import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from typing import cast

from relay_core.deliveries.store import (
    OWNED_TABLES,
    RECENT_NOT_DELIVERED_WINDOW_S,
    SCHEMA_VERSION,
    DeliveryKey,
    OwnedDeliveries,
    SentDeliveryState,
    connect,
)
from relay_core.encryption.stored_value import DamagedValueError
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import SchemaVersionError

_IBKR = RelayId("ibkr")
# A second relay on the same broker: it sends the same trades under the
# same delivery id.
_SECOND_RELAY_ON_IBKR = RelayId("3f9c2a7d")

_OWNER = OwnerId("a" * 32)
_OTHER_OWNER = OwnerId("b" * 32)

_NOW = 1_800_000_000
_NOTIFIER_IDS = ("n1", "n2")


def _key(delivery_id: str = "d1", notifier_id: str = "n1", relay_id: RelayId = _IBKR) -> DeliveryKey:
    return DeliveryKey(relay_id=relay_id, delivery_id=delivery_id, notifier_id=notifier_id)


_KEY = _key()


class _StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "config" / "deliveries.sqlite")
        context = connect(self.db_path)
        self.conn = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.deliveries = OwnedDeliveries(self.conn, _OWNER)
        self.others_deliveries = OwnedDeliveries(self.conn, _OTHER_OWNER)

    def _row(self, key: DeliveryKey = _KEY, owner_id: OwnerId = _OWNER) -> dict[str, object]:
        self.conn.row_factory = sqlite3.Row
        try:
            row = self.conn.execute(
                "SELECT * FROM deliveries WHERE owner_id = ? AND relay_id = ?"
                " AND delivery_id = ? AND notifier_id = ?",
                (owner_id, key.relay_id, key.delivery_id, key.notifier_id),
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
        deliveries: OwnedDeliveries | None = None,
    ) -> None:
        retrying = state == "retrying"
        (deliveries or self.deliveries).record_send_outcome(
            key, notifier_name="Prod hook",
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

    def test_reopening_keeps_rows(self) -> None:
        self._record()
        with connect(self.db_path) as other:
            self.assertEqual(
                OwnedDeliveries(other, _OWNER).get_delivery_states(_IBKR, "d1"),
                {"n1": "delivered"},
            )

    def test_new_file_carries_the_schema_version(self) -> None:
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_file_of_another_schema_version_is_refused(self) -> None:
        self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        self.conn.commit()
        with self.assertRaises(SchemaVersionError) as ctx, connect(self.db_path):
            pass
        self.assertIn("The deliveries db", str(ctx.exception))

    def test_every_table_is_classified_and_an_owned_one_requires_its_owner(self) -> None:
        tables = {
            row[0]
            for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        self.assertEqual(tables, OWNED_TABLES)
        for table in sorted(OWNED_TABLES):
            # PRAGMA table_info rows: (cid, name, type, notnull, default, pk).
            is_required_by_column = {
                row[1]: bool(row[3]) for row in self.conn.execute(f"PRAGMA table_info({table})")
            }
            with self.subTest(table=table):
                self.assertIs(is_required_by_column.get("owner_id"), True)


class TestRecordSendOutcome(_StoreTestCase):
    def test_delivered_row(self) -> None:
        self._record(attempts=2)
        row = self._row()
        self.assertEqual(row["state"], "delivered")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["notifier_name"], "Prod hook")
        self.assertEqual((row["owner_id"], row["relay_id"]), (_OWNER, "ibkr"))
        self.assertIsNone(row["payload"])
        self.assertIsNone(row["next_attempt_at"])
        self.assertEqual((row["created_at"], row["updated_at"]), (_NOW, _NOW))

    def test_retrying_row_keeps_payload_and_next_attempt(self) -> None:
        self._record(state="retrying", error="HTTP 503", next_attempt_at=_NOW + 60)
        row = self._row()
        self.assertEqual(row["state"], "retrying")
        self.assertEqual(self.deliveries.get_retry_payload(_KEY), '{"p":1}')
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
            self.deliveries.record_send_outcome(
                _KEY, notifier_name="n",
                state="retrying", attempts=1, error="HTTP 503", now=_NOW,
            )

    def test_payload_on_a_final_state_is_refused(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "no other state"):
            self.deliveries.record_send_outcome(
                _KEY, notifier_name="n",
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
        self._record(_key("d1", "n2"), state="failed", error="HTTP 400")
        self._record(_key("d2", "n1"), state="failed", error="HTTP 400")
        self.assertEqual(
            self.deliveries.get_delivery_states(_IBKR, "d1"), {"n1": "delivered", "n2": "failed"},
        )


class TestRecordSkipped(_StoreTestCase):
    def test_skipped_row_has_no_attempt(self) -> None:
        self.deliveries.record_skipped(_KEY, notifier_name="Sheet", now=_NOW)
        row = self._row()
        self.assertEqual(row["state"], "skipped")
        self.assertEqual(row["attempts"], 0)
        self.assertIsNone(row["payload"])

    def test_does_not_overwrite_an_existing_outcome(self) -> None:
        self._record(state="delivered")
        self.deliveries.record_skipped(_KEY, notifier_name="Sheet", now=_NOW + 5)
        self.assertEqual(self._row()["state"], "delivered")


class TestPayloadIsEncrypted(_StoreTestCase):
    def test_file_does_not_hold_the_payload_in_plaintext(self) -> None:
        self.deliveries.record_send_outcome(
            _KEY, notifier_name="Prod hook", state="retrying", attempts=1, error=None,
            now=_NOW, payload_json='{"account":"UXXXXXXX"}', next_attempt_at=_NOW,
        )
        for path in Path(self.db_path).parent.iterdir():
            self.assertNotIn(b"UXXXXXXX", path.read_bytes(), path.name)

    def test_payload_moved_to_another_owners_row_is_refused(self) -> None:
        self._record(state="retrying")
        self._record(state="retrying", deliveries=self.others_deliveries)
        self.conn.execute(
            "UPDATE deliveries SET payload ="
            " (SELECT payload FROM deliveries WHERE owner_id = ?) WHERE owner_id = ?",
            (_OWNER, _OTHER_OWNER),
        )
        self.conn.commit()
        with self.assertRaises(DamagedValueError):
            self.others_deliveries.get_retry_payload(_KEY)

    def test_payload_moved_to_another_delivery_is_refused(self) -> None:
        second = _key("d2")
        self._record(state="retrying")
        self._record(second, state="retrying")
        self.conn.execute(
            "UPDATE deliveries SET payload ="
            " (SELECT payload FROM deliveries WHERE delivery_id = 'd1') WHERE delivery_id = 'd2'",
        )
        self.conn.commit()
        with self.assertRaises(DamagedValueError):
            self.deliveries.get_retry_payload(second)

    def test_plaintext_payload_is_refused(self) -> None:
        self._record(state="retrying")
        self.conn.execute("UPDATE deliveries SET payload = '{}'")
        self.conn.commit()
        with self.assertRaises(DamagedValueError):
            self.deliveries.get_retry_payload(_KEY)

    def test_row_that_owes_nothing_has_no_payload(self) -> None:
        self.assertIsNone(self.deliveries.get_retry_payload(_KEY))
        self._record()
        self.assertIsNone(self.deliveries.get_retry_payload(_KEY))


class TestRecordRetryOutcome(_StoreTestCase):
    def test_failed_retry_is_rescheduled_and_keeps_the_payload(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        updated = self.deliveries.record_retry_outcome(
            _KEY, state="retrying", was_sent=True, error="ConnectTimeout",
            now=_NOW + 60, next_attempt_at=_NOW + 360,
        )
        self.assertTrue(updated)
        row = self._row()
        self.assertEqual(row["state"], "retrying")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["retry_count"], 1)
        self.assertEqual(row["last_error"], "ConnectTimeout")
        self.assertEqual(self.deliveries.get_retry_payload(_KEY), '{"p":1}')
        self.assertEqual(row["next_attempt_at"], _NOW + 360)

    def test_successful_retry_drops_the_payload(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        self.deliveries.record_retry_outcome(
            _KEY, state="delivered", was_sent=True, error=None, now=_NOW + 60,
        )
        row = self._row()
        self.assertEqual(row["state"], "delivered")
        self.assertEqual(row["attempts"], 2)
        self.assertIsNone(row["payload"])
        self.assertIsNone(row["next_attempt_at"])
        # The error that caused the retries stays readable.
        self.assertEqual(row["last_error"], "HTTP 503")

    def test_abandoned_retry_drops_the_payload(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        self.deliveries.record_retry_outcome(
            _KEY, state="failed", was_sent=True, error="HTTP 502", now=_NOW + 60,
        )
        row = self._row()
        self.assertEqual((row["state"], row["last_error"]), ("failed", "HTTP 502"))
        self.assertIsNone(row["payload"])

    def test_resolving_without_sending_does_not_count_an_attempt(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        self.deliveries.record_retry_outcome(
            _KEY, state="skipped", was_sent=False, error=None, now=_NOW + 60,
        )
        row = self._row()
        self.assertEqual(row["state"], "skipped")
        self.assertEqual((row["attempts"], row["retry_count"]), (1, 0))
        self.assertIsNone(row["payload"])

    def test_row_no_longer_retrying_is_left_alone(self) -> None:
        self._record(state="delivered")
        updated = self.deliveries.record_retry_outcome(
            _KEY, state="failed", was_sent=True, error="HTTP 500", now=_NOW + 60,
        )
        self.assertFalse(updated)
        self.assertEqual(self._row()["state"], "delivered")

    def test_engine_resend_restarts_the_retry_schedule(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        self.deliveries.record_retry_outcome(
            _KEY, state="retrying", was_sent=True, error="HTTP 503",
            now=_NOW + 60, next_attempt_at=_NOW + 360,
        )
        self._record(state="retrying", error="HTTP 500", now=_NOW + 100)
        self.assertEqual(self._row()["retry_count"], 0)

    def test_retrying_outcome_without_next_attempt_is_refused(self) -> None:
        self._record(state="retrying", error="HTTP 503")
        with self.assertRaisesRegex(RuntimeError, "next attempt time"):
            self.deliveries.record_retry_outcome(
                _KEY, state="retrying", was_sent=True, error="x", now=_NOW,
            )


class TestCountByNotifier(_StoreTestCase):
    def test_empty_db(self) -> None:
        self.assertEqual(self.deliveries.count_deliveries_by_notifier(_NOTIFIER_IDS, _NOW), {})

    def test_last_state_is_the_most_recently_updated_row(self) -> None:
        self._record(_key("d1", "n1"), state="failed", error="HTTP 500", now=_NOW - 100)
        self._record(_key("d2", "n1"), state="delivered", now=_NOW - 10)
        counts = self.deliveries.count_deliveries_by_notifier(_NOTIFIER_IDS, _NOW)["n1"]
        self.assertEqual((counts.last_state, counts.last_at), ("delivered", _NOW - 10))
        self.assertEqual(counts.retrying_count, 0)
        self.assertEqual(counts.recent_not_delivered_count, 1)

    def test_last_state_is_that_of_the_last_row_when_two_end_in_the_same_second(self) -> None:
        for delivery_id, state in (("first", "failed"), ("second", "delivered")):
            self._record(_key(delivery_id), state=state)
        counts = self.deliveries.count_deliveries_by_notifier(_NOTIFIER_IDS, _NOW)["n1"]
        self.assertEqual(counts.last_state, "delivered")

    def test_counts_retrying_and_only_recent_failures(self) -> None:
        old = _NOW - RECENT_NOT_DELIVERED_WINDOW_S - 1
        self._record(_key("d1", "n1"), state="failed", error="HTTP 500", now=old)
        self._record(_key("d2", "n1"), state="failed", error="HTTP 500", now=_NOW - 5)
        self._record(_key("d3", "n1"), state="retrying", now=_NOW - 3)
        self._record(_key("d4", "n1"), state="retrying", now=_NOW - 2)
        self._record(_key("d5", "n2"), state="delivered", now=_NOW - 1)
        counts = self.deliveries.count_deliveries_by_notifier(_NOTIFIER_IDS, _NOW)
        self.assertEqual(counts["n1"].retrying_count, 2)
        self.assertEqual(counts["n1"].recent_not_delivered_count, 1)
        self.assertEqual(counts["n1"].last_state, "retrying")
        self.assertEqual(counts["n2"].retrying_count, 0)
        self.assertEqual(counts["n2"].recent_not_delivered_count, 0)

    def test_failure_resent_by_the_engine_is_not_counted_as_not_delivered(self) -> None:
        """Its trades may be delivered later under another delivery id."""
        self._record(_key("d1", "n1"), state="failed", error="HTTP 503",
                     now=_NOW - 5, is_resent_by_engine=True)
        counts = self.deliveries.count_deliveries_by_notifier(_NOTIFIER_IDS, _NOW)["n1"]
        self.assertEqual(counts.last_state, "failed")
        self.assertEqual(counts.recent_not_delivered_count, 0)

    def test_engine_resend_that_ends_up_abandoned_is_counted(self) -> None:
        self._record(state="failed", error="HTTP 503", now=_NOW - 50, is_resent_by_engine=True)
        self._record(state="failed", error="HTTP 400", now=_NOW - 5)
        counts = self.deliveries.count_deliveries_by_notifier(_NOTIFIER_IDS, _NOW)["n1"]
        self.assertEqual(counts.recent_not_delivered_count, 1)

    def test_skipped_rows_do_not_count_as_the_last_delivery(self) -> None:
        self._record(_key("d1", "n1"), state="delivered", now=_NOW - 100)
        self.deliveries.record_skipped(
            _key("d2", "n1"), notifier_name="n", now=_NOW - 1,
        )
        self.deliveries.record_skipped(
            _key("d2", "n2"), notifier_name="n", now=_NOW - 1,
        )
        counts = self.deliveries.count_deliveries_by_notifier(_NOTIFIER_IDS, _NOW)
        self.assertEqual((counts["n1"].last_state, counts["n1"].last_at), ("delivered", _NOW - 100))
        self.assertEqual((counts["n2"].last_state, counts["n2"].last_at), (None, None))


class TestRelayInTheKey(_StoreTestCase):
    """Two relays on one broker account send the same trades under one delivery id."""

    def test_each_relay_has_its_own_row_for_the_same_delivery_and_notifier(self) -> None:
        self._record(_key("d1", "n1", _IBKR), state="delivered")
        self._record(_key("d1", "n1", _SECOND_RELAY_ON_IBKR), state="failed", error="HTTP 400")
        self.assertEqual(self._row(_key("d1", "n1", _IBKR))["state"], "delivered")
        self.assertEqual(self._row(_key("d1", "n1", _SECOND_RELAY_ON_IBKR))["state"], "failed")

    def test_a_delivery_one_relay_made_is_not_seen_as_made_by_the_other(self) -> None:
        """Or the second relay would skip a notifier that never got its payload."""
        self._record(_key("d1", "n1", _IBKR), state="delivered")
        self.assertEqual(self.deliveries.get_delivery_states(_SECOND_RELAY_ON_IBKR, "d1"), {})

    def test_skipped_is_recorded_per_relay(self) -> None:
        self._record(_key("d1", "n1", _IBKR), state="delivered")
        self.deliveries.record_skipped(
            _key("d1", "n1", _SECOND_RELAY_ON_IBKR), notifier_name="Sheet", now=_NOW,
        )
        self.assertEqual(self._row(_key("d1", "n1", _SECOND_RELAY_ON_IBKR))["state"], "skipped")
        self.assertEqual(self._row(_key("d1", "n1", _IBKR))["state"], "delivered")

    def test_retry_outcome_touches_the_row_of_its_relay_only(self) -> None:
        self._record(_key("d1", "n1", _IBKR), state="retrying", error="HTTP 503")
        self._record(_key("d1", "n1", _SECOND_RELAY_ON_IBKR), state="retrying", error="HTTP 503")
        self.deliveries.record_retry_outcome(
            _key("d1", "n1", _IBKR), state="delivered", was_sent=True, error=None, now=_NOW + 60,
        )
        self.assertEqual(self._row(_key("d1", "n1", _IBKR))["state"], "delivered")
        self.assertEqual(self._row(_key("d1", "n1", _SECOND_RELAY_ON_IBKR))["state"], "retrying")


class TestRowsOfAnotherOwner(_StoreTestCase):
    """Same relay id, delivery id and notifier id, another owner: a different row."""

    def setUp(self) -> None:
        super().setUp()
        self._record(state="retrying", error="HTTP 503", deliveries=self.others_deliveries)

    def test_states_of_a_delivery_do_not_include_them(self) -> None:
        self.assertEqual(self.deliveries.get_delivery_states(_IBKR, "d1"), {})
        self.assertEqual(
            self.others_deliveries.get_delivery_states(_IBKR, "d1"), {"n1": "retrying"},
        )

    def test_recording_an_outcome_makes_a_row_of_ones_own(self) -> None:
        self._record(state="delivered")
        self.assertEqual(self._row()["state"], "delivered")
        self.assertEqual(self._row(owner_id=_OTHER_OWNER)["state"], "retrying")
        self.assertEqual(self.others_deliveries.get_retry_payload(_KEY), '{"p":1}')

    def test_recording_skipped_makes_a_row_of_ones_own(self) -> None:
        self.deliveries.record_skipped(_KEY, notifier_name="Sheet", now=_NOW)
        self.assertEqual(self._row()["state"], "skipped")
        self.assertEqual(self._row(owner_id=_OTHER_OWNER)["state"], "retrying")

    def test_retry_outcome_does_not_reach_them(self) -> None:
        updated = self.deliveries.record_retry_outcome(
            _KEY, state="failed", was_sent=True, error="HTTP 500", now=_NOW + 60,
        )
        self.assertFalse(updated)
        other = self._row(owner_id=_OTHER_OWNER)
        self.assertEqual(other["state"], "retrying")
        self.assertEqual(self.others_deliveries.get_retry_payload(_KEY), '{"p":1}')

    def test_summary_does_not_count_them(self) -> None:
        self.assertEqual(self.deliveries.count_deliveries_by_notifier(_NOTIFIER_IDS, _NOW), {})
        self._record(_key("d2"), state="delivered", now=_NOW - 10)
        counts = self.deliveries.count_deliveries_by_notifier(_NOTIFIER_IDS, _NOW)["n1"]
        self.assertEqual((counts.last_state, counts.retrying_count), ("delivered", 0))
        others = self.others_deliveries.count_deliveries_by_notifier(_NOTIFIER_IDS, _NOW)["n1"]
        self.assertEqual((others.last_state, others.retrying_count), ("retrying", 1))
