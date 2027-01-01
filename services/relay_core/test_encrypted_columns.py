"""Every column of the web console's databases is either readable on purpose
or encrypted, and every encrypted one takes part in the key check and the
key change.

A new column fails the first test until it is listed here. One listed as
encrypted that ``all_owners`` does not know fails the others: a start with
the wrong key would not be refused, or a key change would leave a value
that nothing can read once the old key is deleted.
"""

import contextlib
import sqlite3
import unittest
from collections.abc import Iterator

from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_dbs import prepare_console_dbs
from relay_core.deliveries.store import OWNED_TABLES as DELIVERIES_DB_TABLES
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.encryption.stored_value import find_key_id
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY
from relay_core.stored_keys import find_stored_key_ids
from relay_core.test_console_dbs import _FilledTestCase

_ENCRYPTED = {
    "notifiers": {"settings", "secrets"},
    "google_connections": {"google_account_id", "email", "refresh_token"},
    "deliveries": {"payload", "error_detail"},
    "latest_trades": {"trade"},
    "trade_queue_parts": {"trades"},
    "trade_queue_notifiers": {"code_error"},
}

_READABLE = {
    "notifiers": {
        "id", "owner_id", "type", "name", "enabled", "relays", "created_at", "updated_at",
        "turned_on_at", "paused_by_relayport_at", "paused_after_days",
    },
    # The hash is keyed: it says nothing without the key file.
    "google_connections": {
        "id", "owner_id", "google_account_hash", "created_at", "connected_at", "refreshed_at",
        "ended_at",
    },
    # Of a password and of a session token, only hashes are stored.
    "users": {
        "id", "sign_in_name", "password_hash", "is_admin", "created_at", "password_changed_at",
        "last_sign_in_at",
    },
    "sessions": {"token_hash", "user_id", "created_at", "expires_at"},
    "console_meta": {"key", "value"},
    "deliveries": {
        "owner_id", "relay_id", "delivery_id", "notifier_id", "notifier_name", "state",
        "attempts", "retry_count", "is_resent_by_engine", "has_debug_override", "last_error",
        "created_at", "updated_at", "next_attempt_at", "replay_id", "trade_count",
        "written_trade_count", "lost_trade_count", "stored_bytes", "queued_at", "keep_until",
        "failure_count", "is_loss_reported",
    },
    "trade_queue_parts": {
        "owner_id", "relay_id", "delivery_id", "notifier_id", "replay_id", "part_number",
        "trade_count", "stored_bytes", "unanswered_send_count", "sending_since",
    },
    # A hash of the identifiers a broker gave a trade, as the delivery id is.
    "trade_queue_seen_trades": {"owner_id", "relay_id", "notifier_id", "trade_hash", "seen_at"},
    "trade_queue_direct_sends": {
        "owner_id", "relay_id", "notifier_id", "trade_hash", "unanswered_send_count",
        "last_sent_at",
    },
    "trade_queue_notifiers": {
        "owner_id", "notifier_id", "try_round", "held_until", "hold_cause",
        "hold_failure_count", "first_failure_at", "last_failure_at", "last_success_at",
        "failing_since", "last_counted_failure_at", "pause_warning_due_since",
        "sending_directly_since", "code_error_at",
    },
    "trade_queue_emails": {"owner_id", "notifier_id", "kind", "sent_at"},
    "trade_queue_row_counts": {"owner_id", "counted_minute", "row_count"},
    "user_code_runs": {
        "owner_id", "notifier_id", "ran_at", "trade_count", "request_bytes", "waited_ms",
        "ran_ms", "outcome",
    },
    "latest_trades": {"owner_id", "relay_id", "source", "executed_at", "is_made_up"},
    "latest_trade_settings": {"owner_id", "relay_id", "keeps_latest_trade"},
}

_ENCRYPTED_COLUMNS = [
    (table, column) for table, columns in _ENCRYPTED.items() for column in sorted(columns)
]


@contextlib.contextmanager
def _open_db_of(table: str) -> Iterator[sqlite3.Connection]:
    is_in_deliveries_db = table in DELIVERIES_DB_TABLES
    with (connect_deliveries_db() if is_in_deliveries_db else connect_console_db()) as conn:
        yield conn


def _columns_by_table(conn: sqlite3.Connection) -> dict[str, set[str]]:
    tables = [
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    ]
    return {
        table: {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for table in tables
    }


class TestEncryptedColumns(_FilledTestCase):
    def _key_ids_in(self, table: str, column: str) -> set[str | None]:
        with _open_db_of(table) as conn:
            # A column that some rows leave empty must still hold a value in one.
            return {
                find_key_id(row[0]) for row in conn.execute(
                    f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL",
                )
            }

    def test_every_column_is_listed_as_readable_or_encrypted(self) -> None:
        with connect_console_db() as console_conn, connect_deliveries_db() as deliveries_conn:
            found = {**_columns_by_table(console_conn), **_columns_by_table(deliveries_conn)}
        listed = {
            table: _READABLE.get(table, set()) | _ENCRYPTED.get(table, set())
            for table in _READABLE.keys() | _ENCRYPTED.keys()
        }
        self.assertEqual(found, listed)

    def test_what_is_listed_as_encrypted_is(self) -> None:
        for table, column in _ENCRYPTED_COLUMNS:
            with self.subTest(table=table, column=column):
                self.assertEqual(self._key_ids_in(table, column), {TEST_KEY.key_id})

    def test_key_check_sees_each_encrypted_column_alone(self) -> None:
        for only_table, only_column in _ENCRYPTED_COLUMNS:
            with self.subTest(table=only_table, column=only_column):
                kept: list[tuple[str, str, str]] = []
                with connect_console_db() as conn:
                    conn.execute("DELETE FROM console_meta")
                    conn.commit()
                for table, column in _ENCRYPTED_COLUMNS:
                    if (table, column) == (only_table, only_column):
                        continue
                    with _open_db_of(table) as conn:
                        (value,) = conn.execute(
                            f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL",
                        ).fetchone()
                        kept.append((table, column, value))
                        conn.execute(
                            f"UPDATE {table} SET {column} = 'nothing' WHERE {column} IS NOT NULL",
                        )
                        conn.commit()
                self.assertEqual(find_stored_key_ids(), {TEST_KEY.key_id})
                for table, column, value in kept:
                    with _open_db_of(table) as conn:
                        conn.execute(
                            f"UPDATE {table} SET {column} = ? WHERE {column} = 'nothing'",
                            (value,),
                        )
                        conn.commit()

    def test_key_change_reaches_each_encrypted_column(self) -> None:
        self._change_key()
        prepare_console_dbs(now=200)
        for table, column in _ENCRYPTED_COLUMNS:
            with self.subTest(table=table, column=column):
                self.assertEqual(self._key_ids_in(table, column), {OTHER_KEY.key_id})


# The tests of the imported base class run in its own module.
del _FilledTestCase

if __name__ == "__main__":
    unittest.main()
