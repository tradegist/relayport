"""Tests for dedup module."""

import sqlite3
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

from relay_core.dedup import (
    BOOK_TRADE_WINDOW_SECONDS,
    DEFAULT_RETENTION_DAYS,
    consume_book_trade_keys,
    get_fill_times,
    get_processed_ids,
    get_processed_rows,
    get_recently_processed_order_ids,
    get_retention_days,
    init_db,
    is_processed,
    mark_book_trade_keys,
    mark_processed,
    mark_processed_batch,
    mark_processed_batch_with_orders,
    prune,
)
from relay_core.relay_id import RelayId

_IBKR = RelayId("ibkr")
_KRAKEN = RelayId("kraken")


class TestDedup(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS processed_fills ("
            "  exec_id TEXT PRIMARY KEY,"
            "  order_id TEXT,"
            "  processed_at TEXT DEFAULT (datetime('now')),"
            "  fill_ts INTEGER"
            ")"
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()

    def test_new_exec_id_not_processed(self) -> None:
        assert not is_processed(self.conn, "TX001")

    def test_mark_and_check(self) -> None:
        mark_processed(self.conn, "TX001")
        assert is_processed(self.conn, "TX001")

    def test_mark_idempotent(self) -> None:
        mark_processed(self.conn, "TX001")
        mark_processed(self.conn, "TX001")
        assert is_processed(self.conn, "TX001")

    def test_different_ids_independent(self) -> None:
        mark_processed(self.conn, "TX001")
        assert not is_processed(self.conn, "TX002")

    def test_batch_mark_and_check(self) -> None:
        mark_processed_batch(self.conn, ["E1", "E2", "E3"])
        found = get_processed_ids(self.conn, {"E1", "E3", "E99"})
        assert found == {"E1", "E3"}

    def test_batch_mark_idempotent(self) -> None:
        mark_processed_batch(self.conn, ["E1"])
        mark_processed_batch(self.conn, ["E1"])
        rows = self.conn.execute("SELECT COUNT(*) FROM processed_fills").fetchone()
        assert rows is not None
        assert rows[0] == 1

    def test_get_processed_ids_empty(self) -> None:
        assert get_processed_ids(self.conn, set()) == set()

    def test_get_processed_ids_none_found(self) -> None:
        assert get_processed_ids(self.conn, {"X1", "X2"}) == set()

    def test_prune_old_entries(self) -> None:
        self.conn.execute(
            "INSERT INTO processed_fills (exec_id, processed_at) "
            "VALUES ('OLD001', datetime('now', '-60 days'))"
        )
        self.conn.execute(
            "INSERT INTO processed_fills (exec_id, processed_at) "
            "VALUES ('NEW001', datetime('now'))"
        )
        self.conn.commit()

        deleted = prune(self.conn, days=30)
        assert deleted == 1
        assert not is_processed(self.conn, "OLD001")
        assert is_processed(self.conn, "NEW001")

    def test_prune_nothing_to_delete(self) -> None:
        mark_processed(self.conn, "TX001")
        deleted = prune(self.conn, days=30)
        assert deleted == 0


class TestRetentionDays(unittest.TestCase):
    def test_default_is_90_days(self) -> None:
        with unittest.mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("DEDUP_RETENTION_DAYS", None)
            assert get_retention_days() == DEFAULT_RETENTION_DAYS == 90

    def test_override(self) -> None:
        with unittest.mock.patch.dict("os.environ", {"DEDUP_RETENTION_DAYS": "120"}):
            assert get_retention_days() == 120

    def test_invalid_values_fail_fast(self) -> None:
        for raw in ("0", "-5", "ninety"):
            with (
                self.subTest(raw=raw),
                unittest.mock.patch.dict("os.environ", {"DEDUP_RETENTION_DAYS": raw}),
                self.assertRaises(SystemExit) as cm,
            ):
                get_retention_days()
            assert "DEDUP_RETENTION_DAYS" in str(cm.exception)


class TestMarkProcessedBatchWithOrders(unittest.TestCase):
    """``mark_processed_batch_with_orders`` stores both columns."""

    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS processed_fills ("
            "  exec_id TEXT PRIMARY KEY,"
            "  order_id TEXT,"
            "  processed_at TEXT DEFAULT (datetime('now')),"
            "  fill_ts INTEGER"
            ")"
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()

    def test_records_exec_and_order(self) -> None:
        mark_processed_batch_with_orders(
            self.conn, [("kraken:E1", "O1"), ("kraken:E2", "O1")],
        )
        rows = self.conn.execute(
            "SELECT exec_id, order_id FROM processed_fills ORDER BY exec_id",
        ).fetchall()
        assert rows == [("kraken:E1", "O1"), ("kraken:E2", "O1")]

    def test_is_idempotent(self) -> None:
        mark_processed_batch_with_orders(self.conn, [("kraken:E1", "O1")])
        mark_processed_batch_with_orders(self.conn, [("kraken:E1", "O1")])
        count = self.conn.execute(
            "SELECT COUNT(*) FROM processed_fills",
        ).fetchone()
        assert count is not None
        assert count[0] == 1


class TestFillTimes(unittest.TestCase):
    """``fill_ts`` written by the listener, read by the poller's cross-check."""

    def setUp(self) -> None:
        self.conn = init_db(":memory:")

    def tearDown(self) -> None:
        self.conn.close()

    def test_stores_fill_times_given(self) -> None:
        mark_processed_batch_with_orders(
            self.conn,
            [("ibkr:E1", "O1"), ("ibkr:E1.alias", "O1"), ("ibkr:E2", "O1")],
            {"ibkr:E1": 100, "ibkr:E1.alias": 100},
        )
        assert get_fill_times(self.conn, {"ibkr:E1", "ibkr:E1.alias", "ibkr:E2"}) == {
            "ibkr:E1": 100, "ibkr:E1.alias": 100,
        }

    def test_without_fill_epochs_stores_none(self) -> None:
        mark_processed_batch_with_orders(self.conn, [("ibkr:E1", "O1")])
        assert get_fill_times(self.conn, {"ibkr:E1"}) == {}

    def test_poller_rows_have_no_fill_time(self) -> None:
        mark_processed_batch(self.conn, ["ibkr:P1"])
        assert get_fill_times(self.conn, {"ibkr:P1"}) == {}

    def test_insert_or_ignore_keeps_first_row(self) -> None:
        mark_processed_batch(self.conn, ["ibkr:E1"])
        mark_processed_batch_with_orders(self.conn, [("ibkr:E1", "O1")], {"ibkr:E1": 100})
        assert get_fill_times(self.conn, {"ibkr:E1"}) == {}

    def test_empty_lookup(self) -> None:
        assert get_fill_times(self.conn, set()) == {}


class TestGetProcessedRows(unittest.TestCase):
    """``get_processed_rows`` maps stored exec_ids to their order_id."""

    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS processed_fills ("
            "  exec_id TEXT PRIMARY KEY,"
            "  order_id TEXT,"
            "  processed_at TEXT DEFAULT (datetime('now')),"
            "  fill_ts INTEGER"
            ")"
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()

    def test_empty_input_returns_empty(self) -> None:
        assert get_processed_rows(self.conn, set()) == {}

    def test_missing_ids_omitted(self) -> None:
        mark_processed_batch(self.conn, ["ibkr:A"])
        rows = get_processed_rows(self.conn, {"ibkr:A", "ibkr:B"})
        assert rows == {"ibkr:A": None}

    def test_null_and_populated_order_ids(self) -> None:
        # Poller-style write (order_id NULL) vs listener-style write.
        mark_processed_batch(self.conn, ["ibkr:POLL"])
        mark_processed_batch_with_orders(self.conn, [("ibkr:WS", "42")])
        rows = get_processed_rows(self.conn, {"ibkr:POLL", "ibkr:WS"})
        assert rows == {"ibkr:POLL": None, "ibkr:WS": "42"}


class TestGetRecentlyProcessedOrderIds(unittest.TestCase):
    """``get_recently_processed_order_ids`` honours relay prefix + time window."""

    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS processed_fills ("
            "  exec_id TEXT PRIMARY KEY,"
            "  order_id TEXT,"
            "  processed_at TEXT DEFAULT (datetime('now')),"
            "  fill_ts INTEGER"
            ")"
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()

    def test_returns_orders_processed_in_window(self) -> None:
        mark_processed_batch_with_orders(
            self.conn, [("kraken:E1", "ORDER_A")],
        )
        result = get_recently_processed_order_ids(
            self.conn, _KRAKEN, {"ORDER_A", "ORDER_B"}, within_seconds=120,
        )
        assert result == {"ORDER_A"}

    def test_excludes_orders_outside_window(self) -> None:
        self.conn.execute(
            "INSERT INTO processed_fills (exec_id, order_id, processed_at) "
            "VALUES ('kraken:OLD', 'ORDER_OLD', datetime('now', '-1 hour'))",
        )
        self.conn.commit()
        result = get_recently_processed_order_ids(
            self.conn, _KRAKEN, {"ORDER_OLD"}, within_seconds=120,
        )
        assert result == set()

    def test_isolated_by_relay_prefix(self) -> None:
        mark_processed_batch_with_orders(
            self.conn, [("ibkr:E1", "ORDER_X")],
        )
        result = get_recently_processed_order_ids(
            self.conn, _KRAKEN, {"ORDER_X"}, within_seconds=120,
        )
        assert result == set()

    def test_ignores_rows_with_null_order_id(self) -> None:
        # Poller-marked rows leave order_id NULL — they must never match.
        mark_processed_batch(self.conn, ["kraken:POLLER_ONLY"])
        result = get_recently_processed_order_ids(
            self.conn, _KRAKEN, {"ANY"}, within_seconds=120,
        )
        assert result == set()

    def test_empty_input_returns_empty(self) -> None:
        result = get_recently_processed_order_ids(
            self.conn, _KRAKEN, set(), within_seconds=120,
        )
        assert result == set()


class TestInitDbMigration(unittest.TestCase):
    """``init_db`` adds the ``order_id`` column in-place on existing DBs."""

    def test_migrates_legacy_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            # Simulate a pre-migration database.
            conn = sqlite3.connect(str(db))
            conn.execute(
                "CREATE TABLE processed_fills ("
                "  exec_id TEXT PRIMARY KEY,"
                "  processed_at TEXT DEFAULT (datetime('now'))"
                ")"
            )
            conn.execute("INSERT INTO processed_fills (exec_id) VALUES ('LEGACY')")
            conn.commit()
            conn.close()

            # init_db should add the column without losing the row.
            migrated = init_db(db)
            try:
                cols = [
                    row[1]
                    for row in migrated.execute(
                        "PRAGMA table_info(processed_fills)",
                    )
                ]
                assert "order_id" in cols
                assert "fill_ts" in cols
                rows = migrated.execute(
                    "SELECT exec_id, order_id, fill_ts FROM processed_fills",
                ).fetchall()
                assert rows == [("LEGACY", None, None)]
            finally:
                migrated.close()

    def test_adds_fill_ts_to_order_id_era_schema(self) -> None:
        """Databases deployed before fill_ts (order_id present) gain it in place."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "order_id_era.db"
            conn = sqlite3.connect(str(db))
            conn.execute(
                "CREATE TABLE processed_fills ("
                "  exec_id TEXT PRIMARY KEY,"
                "  order_id TEXT,"
                "  processed_at TEXT DEFAULT (datetime('now'))"
                ")"
            )
            conn.execute(
                "INSERT INTO processed_fills (exec_id, order_id) VALUES ('ibkr:E1', 'O1')",
            )
            conn.commit()
            conn.close()

            migrated = init_db(db)
            try:
                rows = migrated.execute(
                    "SELECT exec_id, order_id, fill_ts FROM processed_fills",
                ).fetchall()
                assert rows == [("ibkr:E1", "O1", None)]
                # The migrated table accepts the new write path.
                mark_processed_batch_with_orders(
                    migrated, [("ibkr:E2", "O2")], {"ibkr:E2": 1_700_000_000},
                )
                assert get_fill_times(migrated, {"ibkr:E1", "ibkr:E2"}) == {
                    "ibkr:E2": 1_700_000_000,
                }
            finally:
                migrated.close()

    def test_idempotent_on_already_migrated_db(self) -> None:
        # Calling init_db twice on the same file must not raise.
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fresh.db"
            init_db(db).close()
            # Second call should detect that order_id already exists
            # and skip the ALTER entirely.
            init_db(db).close()

    def test_concurrent_migration_race_does_not_raise(self) -> None:
        """If two processes pass the PRAGMA check at the same time, only
        one of them wins the writer-lock race — the loser must not crash
        startup. Simulated here by routing init_db through a Connection
        subclass that fails every ALTER TABLE, mimicking the loser
        finding the column already committed.
        """
        class _RaceLosingConnection(sqlite3.Connection):
            def execute(
                self, sql: str, *args: Any,
            ) -> sqlite3.Cursor:
                if "ALTER TABLE" in sql:
                    raise sqlite3.OperationalError(
                        "duplicate column name: order_id",
                    )
                return super().execute(sql, *args)

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            # Build a legacy-schema database that lacks order_id.
            legacy = sqlite3.connect(str(db))
            legacy.execute(
                "CREATE TABLE processed_fills ("
                "  exec_id TEXT PRIMARY KEY,"
                "  processed_at TEXT DEFAULT (datetime('now'))"
                ")"
            )
            legacy.commit()
            legacy.close()

            real_connect = sqlite3.connect

            def racing_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
                kwargs["factory"] = _RaceLosingConnection
                conn: sqlite3.Connection = real_connect(*args, **kwargs)
                return conn

            with unittest.mock.patch("sqlite3.connect", side_effect=racing_connect):
                # Must not raise — the loser's ALTER is swallowed.
                init_db(db).close()

    def test_skips_alter_when_column_already_present(self) -> None:
        """Steady-state init_db must not issue ALTER TABLE — the listener
        opens a fresh connection per flush and a DDL-attempt-per-flush
        would briefly contend for the writer lock for no reason.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fresh.db"
            # First init creates the table with the column already present.
            init_db(db).close()

            # Spy on every SQL statement the second init runs.
            statements: list[str] = []
            real_connect = sqlite3.connect

            def spying_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
                conn: sqlite3.Connection = real_connect(*args, **kwargs)
                conn.set_trace_callback(statements.append)
                return conn

            with unittest.mock.patch("sqlite3.connect", side_effect=spying_connect):
                init_db(db).close()

            assert any("PRAGMA table_info" in s for s in statements)
            assert not any("ALTER TABLE" in s for s in statements)


class TestInitDbFailure(unittest.TestCase):
    def test_open_that_fails_closes_its_connection(self) -> None:
        failing_statements = {
            "the switch to write-ahead mode": "PRAGMA journal_mode",
            "the table": "CREATE TABLE",
            "the read of the columns": "PRAGMA table_info",
        }
        for step, failing_statement in failing_statements.items():
            with self.subTest(fails=step):
                conn = self._open_with_failing_statement(failing_statement)
                with self.assertRaises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")

    def _open_with_failing_statement(self, failing_statement: str) -> sqlite3.Connection:
        """Have ``init_db`` fail at one statement, and return the connection it opened."""
        class _FailsAtOneStatement(sqlite3.Connection):
            def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
                if failing_statement in sql:
                    raise sqlite3.OperationalError("disk I/O error")
                return super().execute(sql, *args)

        opened: list[sqlite3.Connection] = []
        real_connect = sqlite3.connect

        def failing_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            conn: sqlite3.Connection = real_connect(
                *args, factory=_FailsAtOneStatement, **kwargs,
            )
            opened.append(conn)
            self.addCleanup(conn.close)
            return conn

        with tempfile.TemporaryDirectory() as tmp, \
             unittest.mock.patch("sqlite3.connect", side_effect=failing_connect), \
             self.assertRaisesRegex(sqlite3.OperationalError, "disk I/O error"):
            init_db(Path(tmp) / "fills.db")
        self.assertEqual(len(opened), 1)
        return opened[0]


class TestRecentlyProcessedTimeBoundary(unittest.TestCase):
    """Boundary behaviour around the ``within_seconds`` window."""

    def test_just_inside_window(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE processed_fills ("
                "  exec_id TEXT PRIMARY KEY,"
                "  order_id TEXT,"
                "  processed_at TEXT DEFAULT (datetime('now')),"
                "  fill_ts INTEGER"
                ")"
            )
            # Insert with an explicit 5-seconds-ago timestamp so the
            # window boundary can be probed without wall-clock sleeping.
            # (SQLite's default datetime('now') is 1-second precision, so
            # without an explicit value the same-second case is ambiguous.)
            conn.execute(
                "INSERT INTO processed_fills (exec_id, order_id, processed_at) "
                "VALUES (?, ?, datetime('now', '-5 seconds'))",
                ("kraken:E", "ORDER_RECENT"),
            )
            conn.commit()
            # Within 10 s — row is 5 s old, must match.
            assert get_recently_processed_order_ids(
                conn, _KRAKEN, {"ORDER_RECENT"}, within_seconds=10,
            ) == {"ORDER_RECENT"}
            # Within 0 s — row is 5 s old, must not match.
            assert get_recently_processed_order_ids(
                conn, _KRAKEN, {"ORDER_RECENT"}, within_seconds=0,
            ) == set()
        finally:
            conn.close()


class TestBookTradeDedup(unittest.TestCase):
    """Consume-once cross-path dedup for book trades (assignments etc.)."""

    KEY = "U1|TSLA|buy|100|335"

    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE processed_fills ("
            "  exec_id TEXT PRIMARY KEY,"
            "  order_id TEXT,"
            "  processed_at TEXT DEFAULT (datetime('now')),"
            "  fill_ts INTEGER"
            ")"
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()

    def _insert_key(
        self, src: str, key: str, age_seconds: int = 0,
    ) -> None:
        """Insert a book-trade key row with a backdated timestamp."""
        self.conn.execute(
            "INSERT OR REPLACE INTO processed_fills (exec_id, processed_at) "
            "VALUES (?, datetime('now', ?))",
            (f"ibkr:bt:{src}:{key}", f"-{age_seconds} seconds"),
        )
        self.conn.commit()

    def test_no_stored_key_nothing_consumed(self) -> None:
        consumed = consume_book_trade_keys(
            self.conn, _IBKR, "poll", [("E1", self.KEY)],
        )
        assert consumed == set()

    def test_cross_source_consumes_and_marks(self) -> None:
        mark_book_trade_keys(self.conn, _IBKR, "ws", [self.KEY])
        consumed = consume_book_trade_keys(
            self.conn, _IBKR, "poll", [("E1", self.KEY)],
        )
        assert consumed == {"E1"}
        # Key row is gone — consume-once.
        assert get_processed_ids(self.conn, {f"ibkr:bt:ws:{self.KEY}"}) == set()
        # The consumed fill's exec_id is marked so it never re-arrives.
        assert is_processed(self.conn, "ibkr:E1")

    def test_same_source_never_consumes(self) -> None:
        # Two identical single-path events (e.g. partial assignment in
        # equal tranches on consecutive days via Flex only) must BOTH
        # notify — a poll-written key must never suppress a poll fill.
        mark_book_trade_keys(self.conn, _IBKR, "poll", [self.KEY])
        consumed = consume_book_trade_keys(
            self.conn, _IBKR, "poll", [("E1", self.KEY)],
        )
        assert consumed == set()
        assert get_processed_ids(
            self.conn, {f"ibkr:bt:poll:{self.KEY}"},
        ) == {f"ibkr:bt:poll:{self.KEY}"}

    def test_ws_consumes_poll_key(self) -> None:
        mark_book_trade_keys(self.conn, _IBKR, "poll", [self.KEY])
        consumed = consume_book_trade_keys(
            self.conn, _IBKR, "ws", [("W1", self.KEY)],
        )
        assert consumed == {"W1"}

    def test_key_outside_window_not_consumed(self) -> None:
        self._insert_key("ws", self.KEY, age_seconds=BOOK_TRADE_WINDOW_SECONDS + 60)
        consumed = consume_book_trade_keys(
            self.conn, _IBKR, "poll", [("E1", self.KEY)],
        )
        assert consumed == set()
        assert not is_processed(self.conn, "ibkr:E1")

    def test_key_inside_window_consumed(self) -> None:
        self._insert_key("ws", self.KEY, age_seconds=BOOK_TRADE_WINDOW_SECONDS - 60)
        consumed = consume_book_trade_keys(
            self.conn, _IBKR, "poll", [("E1", self.KEY)],
        )
        assert consumed == {"E1"}

    def test_multiset_one_row_consumes_exactly_one_fill(self) -> None:
        # Recovered batch holds two identical-key fills but only one
        # opposite-source row exists: exactly one is consumed, the other
        # survives and must notify (set semantics would drop both).
        mark_book_trade_keys(self.conn, _IBKR, "ws", [self.KEY])
        consumed = consume_book_trade_keys(
            self.conn, _IBKR, "poll", [("E1", self.KEY), ("E2", self.KEY)],
        )
        assert consumed == {"E1"}

    def test_second_consume_finds_nothing(self) -> None:
        mark_book_trade_keys(self.conn, _IBKR, "ws", [self.KEY])
        assert consume_book_trade_keys(
            self.conn, _IBKR, "poll", [("E1", self.KEY)],
        ) == {"E1"}
        assert consume_book_trade_keys(
            self.conn, _IBKR, "poll", [("E2", self.KEY)],
        ) == set()

    def test_mark_replaces_stale_row_timestamp(self) -> None:
        # A stale same-key row must get a fresh processed_at on re-mark,
        # otherwise the old timestamp would put the new event outside
        # the consume window (INSERT OR IGNORE would keep it).
        self._insert_key("ws", self.KEY, age_seconds=BOOK_TRADE_WINDOW_SECONDS + 60)
        mark_book_trade_keys(self.conn, _IBKR, "ws", [self.KEY])
        consumed = consume_book_trade_keys(
            self.conn, _IBKR, "poll", [("E1", self.KEY)],
        )
        assert consumed == {"E1"}

    def test_different_key_not_consumed(self) -> None:
        mark_book_trade_keys(self.conn, _IBKR, "ws", [self.KEY])
        consumed = consume_book_trade_keys(
            self.conn, _IBKR, "poll", [("E1", "U1|TSLA|sell|100|335")],
        )
        assert consumed == set()

    def test_relay_namespaces_isolated(self) -> None:
        mark_book_trade_keys(self.conn, _IBKR, "ws", [self.KEY])
        consumed = consume_book_trade_keys(
            self.conn, _KRAKEN, "poll", [("E1", self.KEY)],
        )
        assert consumed == set()

    def test_bt_rows_invisible_to_order_dedup(self) -> None:
        # Book-trade rows have NULL order_id — the order-level dedup
        # query must never return them.
        mark_book_trade_keys(self.conn, _IBKR, "ws", [self.KEY])
        assert get_recently_processed_order_ids(
            self.conn, _IBKR, {self.KEY}, within_seconds=3600,
        ) == set()
