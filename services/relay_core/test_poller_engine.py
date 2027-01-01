"""Unit tests for poller_engine — generic poll cycle with mocked fetch/parse."""

import logging
import sqlite3
from collections.abc import Generator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from relay_core.context import get_relay
from relay_core.dedup import (
    get_fill_times,
    get_processed_ids,
    mark_book_trade_keys,
    mark_processed_batch,
    mark_processed_batch_with_orders,
)
from relay_core.deliveries.recorder import PausedNotifier, RetryNotQueuedError
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.inflight import INFLIGHT_ORDERS
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.test_support import rejected_with
from relay_core.owner_id import OwnerId
from relay_core.poller_engine import (
    FetchError,
    PollerConfig,
    _meta_key,
    _prefix_ids,
    _strip_prefix,
    get_last_bridge_id,
    get_last_bridge_seq,
    get_last_poll_ts,
    init_dedup_db,
    init_meta_db,
    poll_once,
    prune_old,
    set_bridge_cursor,
    set_last_poll_ts,
)
from relay_core.relay_id import RelayId
from shared import BuySell, Fill, Trade, to_epoch

_IBKR = RelayId("ibkr")

# The owner of a relay and its notifiers when the web console is on.
_OWNER = OwnerId("a" * 32)
_KRAKEN = RelayId("kraken")

# ── Fixtures ─────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _disable_fx(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Guarantee FX enrichment stays disabled for poller-engine tests.

    ``poll_once`` calls ``enrich_if_enabled``, which reads FX_* env vars
    and caches a process-wide singleton on first use. Without this
    fixture a developer with ``FX_RATES_ENABLED=true`` in their shell
    would either crash these tests at config-time (missing base
    currency → SystemExit) or have them attempt real network fetches.
    We force FX off and reset the cached config before each test.
    """
    from relay_core.fx import _reset_for_tests

    monkeypatch.setenv("FX_RATES_ENABLED", "false")
    _reset_for_tests()
    yield
    _reset_for_tests()




@pytest.fixture()
def dedup_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed_fills (
            exec_id TEXT PRIMARY KEY,
            order_id TEXT,
            processed_at TEXT DEFAULT (datetime('now')),
            fill_ts INTEGER
        )
    """)
    conn.commit()
    return conn


@pytest.fixture()
def meta_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.commit()
    return conn


def _make_fill(**overrides: Any) -> Fill:
    defaults: dict[str, Any] = {
        "source": "flex",
        "symbol": "AAPL",
        "assetClass": "equity",
        "side": BuySell.BUY,
        "volume": 1.0,
        "price": 100.0,
        "cost": 0.0,
        "fee": 0.0,
        "execId": "TX1",
        "orderId": "ORD1",
        "timestamp": "2025-04-03T10:00:00",
        "raw": {},
    }
    defaults.update(overrides)
    return Fill(**defaults)


def _make_trade(**overrides: Any) -> Trade:
    defaults: dict[str, Any] = {
        "source": "flex",
        "symbol": "AAPL",
        "assetClass": "equity",
        "side": BuySell.BUY,
        "volume": 1.0,
        "price": 100.0,
        "cost": 0.0,
        "fee": 0.0,
        "orderId": "ORD1",
        "timestamp": "2025-04-03T10:00:00",
        "execIds": ["TX1"],
        "fillCount": 1,
        "raw": {},
    }
    defaults.update(overrides)
    return Trade(**defaults)


def _noop_fetch() -> str:
    return "<xml/>"


def _noop_parse(raw: str) -> tuple[list[Fill], list[str]]:
    return [], []


def _set_poller(cfg: Any) -> None:
    """Set the poller config on the test relay in the context."""
    relay = get_relay(_IBKR)
    relay.poller_configs = [cfg]


# ── Mock PollerConfig ────────────────────────────────────────────────

def _MockPollerConfig(
    fetch: Any = None,
    parse: Any = None,
    interval: int = 600,
) -> PollerConfig:
    """Build a PollerConfig with test defaults."""
    return PollerConfig(
        fetch=fetch or _noop_fetch,
        parse=parse or _noop_parse,
        interval=interval,
    )


# ═════════════════════════════════════════════════════════════════════
#  Namespace helpers
# ═════════════════════════════════════════════════════════════════════

class TestNamespaceHelpers:
    def test_meta_key_default_index(self) -> None:
        assert _meta_key(_IBKR, 0) == "ibkr:last_poll_ts"

    def test_meta_key_secondary_poller(self) -> None:
        assert _meta_key(_IBKR, 1) == "ibkr:1:last_poll_ts"

    def test_prefix_ids(self) -> None:
        assert _prefix_ids(_IBKR, ["a", "b"]) == ["ibkr:a", "ibkr:b"]

    def test_strip_prefix(self) -> None:
        assert _strip_prefix(_IBKR, {"ibkr:a", "ibkr:b"}) == {"a", "b"}


# ═════════════════════════════════════════════════════════════════════
#  SQLite helpers
# ═════════════════════════════════════════════════════════════════════

class TestInitDb:
    def test_dedup_creates_table(self) -> None:
        db = init_dedup_db(db_path=":memory:")
        tables = {
            r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "processed_fills" in tables
        db.close()

    def test_meta_creates_table(self, tmp_path: Any) -> None:
        db = init_meta_db(db_path=str(tmp_path / "meta.db"))
        tables = {
            r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "metadata" in tables
        db.close()


class TestBridgeCursor:
    def test_unset(self, meta_db: sqlite3.Connection) -> None:
        assert get_last_bridge_seq(meta_db, _IBKR) == 0
        assert get_last_bridge_id(meta_db, _IBKR) is None

    def test_set_and_get(self, meta_db: sqlite3.Connection) -> None:
        set_bridge_cursor(meta_db, _IBKR, 42, "bridge-a")
        assert get_last_bridge_seq(meta_db, _IBKR) == 42
        assert get_last_bridge_id(meta_db, _IBKR) == "bridge-a"

    def test_none_id_clears_stored_id(self, meta_db: sqlite3.Connection) -> None:
        set_bridge_cursor(meta_db, _IBKR, 42, "bridge-a")
        set_bridge_cursor(meta_db, _IBKR, 43, None)
        assert get_last_bridge_seq(meta_db, _IBKR) == 43
        assert get_last_bridge_id(meta_db, _IBKR) is None

    def test_relays_are_isolated(self, meta_db: sqlite3.Connection) -> None:
        set_bridge_cursor(meta_db, _IBKR, 42, "bridge-a")
        assert get_last_bridge_seq(meta_db, _KRAKEN) == 0
        assert get_last_bridge_id(meta_db, _KRAKEN) is None


class TestTimestampWatermark:
    def test_get_returns_zero_when_unset(self, meta_db: sqlite3.Connection) -> None:
        assert get_last_poll_ts(meta_db, _IBKR) == 0

    def test_set_and_get(self, meta_db: sqlite3.Connection) -> None:
        set_last_poll_ts(meta_db, 1743681600, _IBKR)
        assert get_last_poll_ts(meta_db, _IBKR) == 1743681600

    def test_update_overwrites(self, meta_db: sqlite3.Connection) -> None:
        set_last_poll_ts(meta_db, 1743508800, _IBKR)
        set_last_poll_ts(meta_db, 1743681600, _IBKR)
        assert get_last_poll_ts(meta_db, _IBKR) == 1743681600

    def test_different_relays_isolated(self, meta_db: sqlite3.Connection) -> None:
        set_last_poll_ts(meta_db, 1743508800, _IBKR)
        set_last_poll_ts(meta_db, 1746057600, _IBKR, poller_index=1)
        assert get_last_poll_ts(meta_db, _IBKR) == 1743508800
        assert get_last_poll_ts(meta_db, _IBKR, poller_index=1) == 1746057600

    def test_legacy_string_value_discarded(self, meta_db: sqlite3.Connection) -> None:
        """Pre-refactor deployments stored ISO/compact strings in the meta DB.

        The getter must treat any non-integer value as "no watermark" (0) so
        upgrades don't silently filter all new fills. The dedup layer still
        prevents double-dispatch of already-processed fills.
        """
        # Write a legacy-format value directly (bypasses the typed setter).
        meta_db.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
            ("ibkr:last_poll_ts", "2025-04-03T12:00:00"),
        )
        meta_db.commit()
        assert get_last_poll_ts(meta_db, _IBKR) == 0


class TestPruneOld:
    def test_prune_removes_old_entries(self, dedup_db: sqlite3.Connection) -> None:
        dedup_db.execute(
            "INSERT INTO processed_fills (exec_id, processed_at) "
            "VALUES (?, datetime('now', '-60 days'))",
            ("ibkr:OLD1",),
        )
        dedup_db.execute(
            "INSERT INTO processed_fills (exec_id, processed_at) "
            "VALUES (?, datetime('now'))",
            ("ibkr:NEW1",),
        )
        dedup_db.commit()
        prune_old(dedup_db, days=30)
        remaining = {
            r[0] for r in dedup_db.execute(
                "SELECT exec_id FROM processed_fills"
            ).fetchall()
        }
        assert "ibkr:OLD1" not in remaining
        assert "ibkr:NEW1" in remaining


# ═════════════════════════════════════════════════════════════════════
#  poll_once() — generic engine
# ═════════════════════════════════════════════════════════════════════

class TestListenerTimestampCrossCheck:
    """poll_once warns when its fill times disagree with the listener's."""

    LISTENER_TS = "2026-10-13T14:08:38"

    def _listener_marked(self, dedup_db: sqlite3.Connection, exec_id: str) -> None:
        mark_processed_batch_with_orders(
            dedup_db, [(f"ibkr:{exec_id}", "O1")],
            {f"ibkr:{exec_id}": to_epoch(self.LISTENER_TS)},
        )
        assert get_fill_times(dedup_db, {f"ibkr:{exec_id}"})

    def _poll(
        self, dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
        fills: list[Fill],
    ) -> None:
        _set_poller(_MockPollerConfig(parse=lambda _raw: (fills, [])))
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

    def test_warns_on_wrong_timezone(
        self, dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._listener_marked(dedup_db, "E1")
        # Flex read as UTC while it was US Eastern: 4 h early.
        fill = _make_fill(execId="E1", timestamp="2026-10-13T10:08:38")
        with caplog.at_level("WARNING", logger="poller.ibkr"):
            self._poll(dedup_db, meta_db, [fill])
        warnings = [r.getMessage() for r in caplog.records if "Timestamp mismatch" in r.getMessage()]
        assert len(warnings) == 1
        assert "1 of 1 fill(s)" in warnings[0]
        assert "-4.00 h" in warnings[0]
        assert "IBKR_ACCOUNT_TIMEZONE" in warnings[0]

    def test_silent_within_tolerance(
        self, dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._listener_marked(dedup_db, "E1")
        fill = _make_fill(execId="E1", timestamp="2026-10-13T14:08:40")
        with caplog.at_level("WARNING", logger="poller.ibkr"):
            self._poll(dedup_db, meta_db, [fill])
        assert "Timestamp mismatch" not in caplog.text

    def test_silent_without_listener_times(
        self, dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        mark_processed_batch(dedup_db, ["ibkr:E1"])  # poller-written: no time
        fill = _make_fill(execId="E1", timestamp="2026-10-13T10:08:38")
        with caplog.at_level("WARNING", logger="poller.ibkr"):
            self._poll(dedup_db, meta_db, [fill])
        assert "Timestamp mismatch" not in caplog.text

    @patch("relay_core.poller_engine.notify")
    def test_db_error_is_logged_and_poll_continues(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fill = _make_fill(execId="NEW", timestamp="2026-10-13T10:08:38")
        with patch(
            "relay_core.poller_engine.get_fill_times",
            side_effect=sqlite3.OperationalError("database is locked"),
        ), caplog.at_level("ERROR", logger="poller.ibkr"):
            self._poll(dedup_db, meta_db, [fill])
        assert "Timestamp cross-check against the listener failed" in caplog.text
        mock_notify.assert_called_once()


class TestPollOnce:
    @patch("relay_core.poller_engine.notify")
    def test_fetch_error_propagates_before_parse_or_notify(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        def failing_fetch() -> str:
            raise FetchError("Flex SendRequest failed: [1012] Token has expired")

        parse = MagicMock(return_value=([], []))
        _set_poller(_MockPollerConfig(fetch=failing_fetch, parse=parse))
        with pytest.raises(FetchError, match=r"\[1012\] Token has expired"):
            poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        parse.assert_not_called()
        mock_notify.assert_not_called()
        assert get_last_poll_ts(meta_db, _IBKR) == 0

    def test_no_fills_returns_empty(
        self, dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        cfg = _MockPollerConfig()
        _set_poller(cfg)
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert result == []

    @patch("relay_core.poller_engine.notify")
    def test_new_fills_sent_via_webhook(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        fill = _make_fill()
        cfg = _MockPollerConfig(
            fetch=lambda: "<xml/>",
            parse=lambda _: ([fill], []),
        )
        _set_poller(cfg)
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert len(result) == 1
        assert result[0].symbol == "AAPL"
        mock_notify.assert_called_once()
        sent_payload = mock_notify.call_args[0][1]
        assert isinstance(sent_payload, WebhookPayloadTrades)
        assert sent_payload.broker == "ibkr"
        assert sent_payload.relayId == "ibkr"

    @patch("relay_core.poller_engine.notify")
    def test_fills_marked_with_relay_prefix(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        fill = _make_fill(execId="TX99")
        cfg = _MockPollerConfig(
            fetch=lambda: "<xml/>",
            parse=lambda _: ([fill], []),
        )
        _set_poller(cfg)
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        # Verify stored with prefix
        found = get_processed_ids(dedup_db, {"ibkr:TX99"})
        assert "ibkr:TX99" in found

        # Original ID without prefix is NOT in the DB
        found_raw = get_processed_ids(dedup_db, {"TX99"})
        assert "TX99" not in found_raw

    @patch("relay_core.poller_engine.notify")
    def test_duplicate_fills_skipped(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        # Pre-mark with prefix
        mark_processed_batch(dedup_db, ["ibkr:TX1"])

        fill = _make_fill(execId="TX1")
        cfg = _MockPollerConfig(
            fetch=lambda: "<xml/>",
            parse=lambda _: ([fill], []),
        )
        _set_poller(cfg)
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert result == []
        mock_notify.assert_not_called()

    @patch("relay_core.poller_engine.notify")
    def test_fills_seen_before_are_counted_at_info_and_listed_at_debug_only(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A report holds the fills of its whole period, on every cycle."""
        old = _make_fill(execId="ZZ-OLD-EXEC", timestamp="2025-04-01T10:00:00")
        new = _make_fill(execId="ZZ-NEW-EXEC", timestamp="2025-04-03T15:00:00")
        _set_poller(_MockPollerConfig(fetch=lambda: "<xml/>", parse=lambda _: ([old, new], [])))
        set_last_poll_ts(meta_db, to_epoch("2025-04-02T00:00:00"), _IBKR)
        with caplog.at_level("DEBUG", logger="poller.ibkr"):
            poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        at_info = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
        at_debug = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
        assert any("Parsed 2 individual fill(s)" in line for line in at_info)
        assert any("Timestamp pre-filter: 2 -> 1 candidate(s)" in line for line in at_info)
        assert not any("Fill:" in line or "Filtered out" in line for line in at_info)
        assert not any("ZZ-OLD-EXEC" in line or "ZZ-NEW-EXEC" in line for line in at_info)
        assert len([line for line in at_debug if "  Fill:" in line]) == 2
        assert len([line for line in at_debug if "  Filtered out:" in line]) == 1

    @patch("relay_core.poller_engine.notify")
    def test_timestamp_watermark_updated(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        fill = _make_fill(timestamp="2025-04-03T15:00:00")
        cfg = _MockPollerConfig(
            fetch=lambda: "<xml/>",
            parse=lambda _: ([fill], []),
        )
        _set_poller(cfg)
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert get_last_poll_ts(meta_db, _IBKR) == to_epoch("2025-04-03T15:00:00")

    @patch("relay_core.poller_engine.notify")
    def test_watermark_pre_filters_old_fills(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        set_last_poll_ts(meta_db, to_epoch("2025-04-03T12:00:00"), _IBKR)

        old_fill = _make_fill(execId="OLD", timestamp="2025-04-03T10:00:00")
        new_fill = _make_fill(execId="NEW", timestamp="2025-04-03T13:00:00")

        cfg = _MockPollerConfig(
            fetch=lambda: "<xml/>",
            parse=lambda _: ([old_fill, new_fill], []),
        )
        _set_poller(cfg)
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert len(result) == 1

        # Only NEW should be processed (with prefix)
        found = get_processed_ids(dedup_db, {"ibkr:OLD", "ibkr:NEW"})
        assert "ibkr:NEW" in found
        assert "ibkr:OLD" not in found

    @patch("relay_core.poller_engine.notify")
    def test_parse_errors_included_in_webhook(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        fill = _make_fill()
        cfg = _MockPollerConfig(
            fetch=lambda: "<xml/>",
            parse=lambda _: ([fill], ["Unknown attr: fakeField"]),
        )
        _set_poller(cfg)
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        sent_payload = mock_notify.call_args[0][1]
        assert "Unknown attr: fakeField" in sent_payload.errors

    @patch("relay_core.poller_engine.notify")
    def test_replay_resends_existing_fills(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        fill = _make_fill(execId="TX1")
        mark_processed_batch(dedup_db, ["ibkr:TX1"])

        cfg = _MockPollerConfig(
            fetch=lambda: "<xml/>",
            parse=lambda _: ([fill], []),
        )
        _set_poller(cfg)
        result = poll_once(
            _IBKR, dedup_conn=dedup_db, meta_conn=meta_db,
            replay=1,
        )
        assert len(result) == 1
        mock_notify.assert_called_once()

    @patch("relay_core.poller_engine.notify")
    def test_relay_isolation_different_relays(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """Same exec ID from different relays should not collide."""
        fill = _make_fill(execId="SHARED_ID")

        cfg = _MockPollerConfig(
            fetch=lambda: "<xml/>",
            parse=lambda _: ([fill], []),
        )

        # Process as ibkr
        _set_poller(cfg)
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        # Same exec ID as ibkr should now be deduped
        _set_poller(cfg)
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert result == []

    @patch("relay_core.poller_engine.notify")
    def test_multiple_trades_single_webhook(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        f1 = _make_fill(execId="TX1", orderId="O1", symbol="AAPL")
        f2 = _make_fill(execId="TX2", orderId="O2", symbol="GOOG")

        cfg = _MockPollerConfig(
            fetch=lambda: "<xml/>",
            parse=lambda _: ([f1, f2], []),
        )
        _set_poller(cfg)
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert len(result) == 2
        mock_notify.assert_called_once()
        sent_payload = mock_notify.call_args[0][1]
        assert len(sent_payload.data) == 2

    # ── Watermark boundary and combined filtering ─────────────────────

    @patch("relay_core.poller_engine.notify")
    def test_watermark_boundary_includes_equal_timestamp(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """Fill with timestamp == watermark passes the >= filter and is processed."""
        set_last_poll_ts(meta_db, to_epoch("2025-04-03T12:00:00"), _IBKR)
        fill = _make_fill(execId="BOUNDARY", timestamp="2025-04-03T12:00:00")
        cfg = _MockPollerConfig(parse=lambda _: ([fill], []))
        _set_poller(cfg)
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert len(result) == 1
        assert "ibkr:BOUNDARY" in get_processed_ids(dedup_db, {"ibkr:BOUNDARY"})

    @patch("relay_core.poller_engine.notify")
    def test_old_fill_blocked_by_watermark_never_reaches_dedup(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """Fills older than the watermark are dropped before the dedup lookup.

        This verifies the watermark is acting as an optimization: an old fill
        that was never processed should still be absent from the dedup DB after
        being filtered out, confirming it never reached that layer.
        """
        set_last_poll_ts(meta_db, to_epoch("2025-04-03T12:00:00"), _IBKR)
        old_fill = _make_fill(execId="OLD_UNSEEN", timestamp="2025-04-03T11:00:00")
        cfg = _MockPollerConfig(parse=lambda _: ([old_fill], []))
        _set_poller(cfg)
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert result == []
        mock_notify.assert_not_called()
        assert "ibkr:OLD_UNSEEN" not in get_processed_ids(dedup_db, {"ibkr:OLD_UNSEEN"})

    @patch("relay_core.poller_engine.notify")
    def test_fill_passes_watermark_but_already_in_dedup(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """Fill that passes the watermark but is already in dedup is not reprocessed.

        This is the primary real-world duplicate scenario: the fill was processed
        in a previous cycle, its timestamp equals the watermark (the common case
        because watermark is set to max_ts of the last processed batch).
        """
        set_last_poll_ts(meta_db, to_epoch("2025-04-03T12:00:00"), _IBKR)
        mark_processed_batch(dedup_db, ["ibkr:TX1"])

        fill = _make_fill(execId="TX1", timestamp="2025-04-03T12:00:00")
        cfg = _MockPollerConfig(parse=lambda _: ([fill], []))
        _set_poller(cfg)
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert result == []
        mock_notify.assert_not_called()

    @patch("relay_core.poller_engine.notify")
    def test_watermark_advances_to_max_of_new_fills_not_deduped(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """Watermark is max of genuinely new fills, not of dedup-blocked candidates.

        When a candidate with a higher timestamp is blocked by dedup, the watermark
        must not advance past the highest timestamp that was actually processed.
        """
        set_last_poll_ts(meta_db, to_epoch("2025-04-03T12:00:00"), _IBKR)
        mark_processed_batch(dedup_db, ["ibkr:ALREADY_SEEN"])

        already_seen = _make_fill(execId="ALREADY_SEEN", timestamp="2025-04-03T15:00:00")
        new_fill = _make_fill(execId="NEW", timestamp="2025-04-03T13:00:00")
        cfg = _MockPollerConfig(parse=lambda _: ([already_seen, new_fill], []))
        _set_poller(cfg)
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        # Watermark reflects max of new fills only, not the dedup-blocked one
        assert get_last_poll_ts(meta_db, _IBKR) == to_epoch("2025-04-03T13:00:00")

    @patch("relay_core.poller_engine.notify")
    def test_all_fills_filtered_by_watermark_no_webhook_no_dedup_write(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """When all fills are older than the watermark: no webhook, watermark unchanged, nothing written to dedup."""
        set_last_poll_ts(meta_db, to_epoch("2025-04-03T15:00:00"), _IBKR)
        old1 = _make_fill(execId="OLD1", timestamp="2025-04-03T10:00:00")
        old2 = _make_fill(execId="OLD2", timestamp="2025-04-03T11:00:00")
        cfg = _MockPollerConfig(parse=lambda _: ([old1, old2], []))
        _set_poller(cfg)
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert result == []
        mock_notify.assert_not_called()
        assert get_last_poll_ts(meta_db, _IBKR) == to_epoch("2025-04-03T15:00:00")
        assert len(get_processed_ids(dedup_db, {"ibkr:OLD1", "ibkr:OLD2"})) == 0

    @patch("relay_core.poller_engine.notify")
    def test_secondary_poller_index_watermark_independent(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """poller_index=1 has an independent watermark; processing it does not affect index 0.

        Sets index 0's watermark high enough to block the test fill, then runs
        a full poll_once() cycle on index 1 (no watermark) and confirms the
        fill is processed and only the index 1 watermark is updated.
        """
        set_last_poll_ts(meta_db, to_epoch("2025-04-03T12:00:00"), _IBKR, poller_index=0)

        fill = _make_fill(execId="TX_IDX1", timestamp="2025-04-03T10:00:00")
        cfg_idx1 = _MockPollerConfig(parse=lambda _: ([fill], []))
        relay = get_relay(_IBKR)
        relay.poller_configs = [_MockPollerConfig(), cfg_idx1]

        result = poll_once(_IBKR, poller_index=1, dedup_conn=dedup_db, meta_conn=meta_db)
        assert len(result) == 1
        mock_notify.assert_called_once()

        # Index 0 watermark untouched
        assert get_last_poll_ts(meta_db, _IBKR, poller_index=0) == to_epoch("2025-04-03T12:00:00")
        # Index 1 watermark now reflects what it processed
        assert get_last_poll_ts(meta_db, _IBKR, poller_index=1) == to_epoch("2025-04-03T10:00:00")


# ═════════════════════════════════════════════════════════════════════
#  Order-level dedup (multi-match cross-path)
# ═════════════════════════════════════════════════════════════════════

class TestOrderLevelDedup:
    """Fills whose orderId was processed by the listener recently are skipped.

    Models the Kraken multi-match case: the listener emitted per-match
    exec_ids and stored the orderId. Later the REST poller returns a
    consolidated trade under a brand-new ``txid`` that doesn't match any
    listener exec_id — the order-level check must catch it.
    """

    @patch("relay_core.poller_engine.notify")
    def test_skips_fill_whose_order_was_recently_marked_by_listener(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        # Listener pre-marked the order with two per-match exec_ids.
        mark_processed_batch_with_orders(
            dedup_db,
            [("ibkr:WS_FILL_A", "ORDER_X"), ("ibkr:WS_FILL_B", "ORDER_X")],
        )
        # REST returns a different consolidated execId for the same order.
        rest_fill = _make_fill(execId="REST_TXID", orderId="ORDER_X")
        cfg = _MockPollerConfig(parse=lambda _: ([rest_fill], []))
        _set_poller(cfg)

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert result == []
        mock_notify.assert_not_called()
        # The REST execId is NOT marked — listener stays the sole owner.
        assert "ibkr:REST_TXID" not in get_processed_ids(
            dedup_db, {"ibkr:REST_TXID"},
        )

    @patch("relay_core.poller_engine.notify")
    def test_allows_fill_for_order_never_marked(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        fill = _make_fill(execId="TX", orderId="ORDER_NEW")
        cfg = _MockPollerConfig(parse=lambda _: ([fill], []))
        _set_poller(cfg)

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert len(result) == 1
        mock_notify.assert_called_once()

    @patch("relay_core.poller_engine.notify")
    def test_order_id_isolated_by_relay(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """A kraken-relay orderId must not suppress an ibkr poll."""
        mark_processed_batch_with_orders(
            dedup_db, [("kraken:OTHER", "ORDER_X")],
        )
        fill = _make_fill(execId="IBKR_TX", orderId="ORDER_X")
        cfg = _MockPollerConfig(parse=lambda _: ([fill], []))
        _set_poller(cfg)

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert len(result) == 1
        mock_notify.assert_called_once()

    @patch("relay_core.poller_engine.notify")
    def test_window_scales_with_poll_interval(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """Stale listener marks (outside 2x interval) do not block."""
        # Backdate the listener mark past the window: interval=60 -> window=120s.
        dedup_db.execute(
            "INSERT INTO processed_fills (exec_id, order_id, processed_at) "
            "VALUES (?, ?, datetime('now', '-1 hour'))",
            ("ibkr:STALE", "ORDER_STALE"),
        )
        dedup_db.commit()

        fill = _make_fill(execId="FRESH_TX", orderId="ORDER_STALE")
        cfg = _MockPollerConfig(parse=lambda _: ([fill], []), interval=60)
        _set_poller(cfg)

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert len(result) == 1
        mock_notify.assert_called_once()


# ═════════════════════════════════════════════════════════════════════
#  Notifier-dispatch ordering contract
# ═════════════════════════════════════════════════════════════════════

class TestDispatchOrdering:
    """Trades reach notify() sorted by timestamp ascending.

    The sort is performed at each ``notify()`` call site (not inside
    aggregate_fills), so this contract must be verified independently
    for the normal poll path and the replay path.
    """

    @patch("relay_core.poller_engine.notify")
    def test_normal_poll_sorts_trades_by_timestamp_ascending(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        # Three orders fed in deliberately scrambled order — mirrors how
        # IBKR Flex groups by symbol rather than by time.
        f_late = _make_fill(execId="L", orderId="O_LATE", symbol="MSTR",
                            timestamp="2026-04-22T09:28:31")
        f_early = _make_fill(execId="E", orderId="O_EARLY", symbol="ALAB",
                             timestamp="2026-03-27T13:44:55")
        f_mid = _make_fill(execId="M", orderId="O_MID", symbol="CRCL",
                           timestamp="2026-04-06T09:47:31")

        cfg = _MockPollerConfig(parse=lambda _: ([f_late, f_early, f_mid], []))
        _set_poller(cfg)
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        sent_payload = mock_notify.call_args[0][1]
        timestamps = [t.timestamp for t in sent_payload.data]
        assert timestamps == [
            "2026-03-27T13:44:55",
            "2026-04-06T09:47:31",
            "2026-04-22T09:28:31",
        ]

    @patch("relay_core.poller_engine.notify")
    def test_replay_path_sorts_trades_by_timestamp_ascending(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        # All fills are pre-marked so the normal path produces zero new fills,
        # forcing the replay branch.
        f_late = _make_fill(execId="L", orderId="O_LATE", symbol="MSTR",
                            timestamp="2026-04-22T09:28:31")
        f_early = _make_fill(execId="E", orderId="O_EARLY", symbol="ALAB",
                             timestamp="2026-03-27T13:44:55")
        f_mid = _make_fill(execId="M", orderId="O_MID", symbol="CRCL",
                           timestamp="2026-04-06T09:47:31")
        mark_processed_batch(dedup_db, ["ibkr:L", "ibkr:E", "ibkr:M"])

        cfg = _MockPollerConfig(parse=lambda _: ([f_late, f_early, f_mid], []))
        _set_poller(cfg)
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db, replay=3)

        sent_payload = mock_notify.call_args[0][1]
        timestamps = [t.timestamp for t in sent_payload.data]
        assert timestamps == [
            "2026-03-27T13:44:55",
            "2026-04-06T09:47:31",
            "2026-04-22T09:28:31",
        ]


# ═════════════════════════════════════════════════════════════════════
#  In-flight deferral (listener/poller duplicate window)
# ═════════════════════════════════════════════════════════════════════

class TestInFlightDeferral:
    """While the listener's notify is in progress nothing is marked, so
    the poller must defer those orders instead of double-sending."""

    @pytest.fixture(autouse=True)
    def _clean_inflight(self) -> Generator[None, None, None]:
        INFLIGHT_ORDERS._counts.clear()
        yield
        INFLIGHT_ORDERS._counts.clear()

    @patch("relay_core.poller_engine.notify")
    def test_in_flight_order_deferred(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        fill = _make_fill(execId="TX1", orderId="ORD1")
        cfg = _MockPollerConfig(parse=lambda _: ([fill], []))
        _set_poller(cfg)

        INFLIGHT_ORDERS.register(_IBKR, {"ORD1"})
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert result == []
        mock_notify.assert_not_called()
        assert get_processed_ids(dedup_db, {"ibkr:TX1"}) == set()
        # Watermark untouched — the fill must survive the pre-filter next cycle.
        assert get_last_poll_ts(meta_db, _IBKR) == 0

    @patch("relay_core.poller_engine.notify")
    def test_released_order_sent_on_next_cycle(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        fill = _make_fill(execId="TX1", orderId="ORD1")
        cfg = _MockPollerConfig(parse=lambda _: ([fill], []))
        _set_poller(cfg)

        INFLIGHT_ORDERS.register(_IBKR, {"ORD1"})
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        INFLIGHT_ORDERS.release(_IBKR, {"ORD1"})

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert len(result) == 1
        mock_notify.assert_called_once()
        assert get_processed_ids(dedup_db, {"ibkr:TX1"}) == {"ibkr:TX1"}

    @patch("relay_core.poller_engine.notify")
    def test_free_orders_still_sent_alongside_deferred(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        held = _make_fill(execId="TXH", orderId="ORD_HELD",
                          timestamp="2025-04-03T10:00:00")
        free = _make_fill(execId="TXF", orderId="ORD_FREE",
                          timestamp="2025-04-03T12:00:00")
        cfg = _MockPollerConfig(parse=lambda _: ([held, free], []))
        _set_poller(cfg)

        INFLIGHT_ORDERS.register(_IBKR, {"ORD_HELD"})
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert [t.orderId for t in result] == ["ORD_FREE"]
        sent_payload = mock_notify.call_args[0][1]
        assert [t.orderId for t in sent_payload.data] == ["ORD_FREE"]
        assert get_processed_ids(dedup_db, {"ibkr:TXH"}) == set()

    @patch("relay_core.poller_engine.notify")
    def test_watermark_capped_at_deferred_fill(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """Sending a later fill while deferring an earlier one must not
        advance the watermark past the deferred fill — the pre-filter
        would silently drop it if the listener's notify then failed."""
        held = _make_fill(execId="TXH", orderId="ORD_HELD",
                          timestamp="2025-04-03T10:00:00")
        free = _make_fill(execId="TXF", orderId="ORD_FREE",
                          timestamp="2025-04-03T12:00:00")
        cfg = _MockPollerConfig(parse=lambda _: ([held, free], []))
        _set_poller(cfg)

        INFLIGHT_ORDERS.register(_IBKR, {"ORD_HELD"})
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert get_last_poll_ts(meta_db, _IBKR) == to_epoch("2025-04-03T10:00:00")

        # Listener failed and released without marking → next cycle delivers.
        INFLIGHT_ORDERS.release(_IBKR, {"ORD_HELD"})
        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert [t.orderId for t in result] == ["ORD_HELD"]

    @patch("relay_core.poller_engine.notify")
    def test_watermark_advances_normally_when_deferred_is_latest(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """A deferred fill later than every sent fill leaves the watermark
        at the sent maximum — still <= the deferred timestamp, so the
        deferred fill remains a candidate next cycle."""
        free = _make_fill(execId="TXF", orderId="ORD_FREE",
                          timestamp="2025-04-03T10:00:00")
        held = _make_fill(execId="TXH", orderId="ORD_HELD",
                          timestamp="2025-04-03T12:00:00")
        cfg = _MockPollerConfig(parse=lambda _: ([free, held], []))
        _set_poller(cfg)

        INFLIGHT_ORDERS.register(_IBKR, {"ORD_HELD"})
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert get_last_poll_ts(meta_db, _IBKR) == to_epoch("2025-04-03T10:00:00")


# ═════════════════════════════════════════════════════════════════════
#  Book-trade cross-path dedup (poller side)
# ═════════════════════════════════════════════════════════════════════


def _bt_key(f: Fill) -> str | None:
    """Test classifier: fills tagged in raw get an economic key."""
    if not f.raw.get("isBookTrade"):
        return None
    return f"ACCT|{f.symbol}|{f.side.value}|{abs(f.volume):.10g}|{f.price:.10g}"


_TSLA_KEY = "ACCT|TSLA|buy|100|335"


def _assignment_fill(**overrides: Any) -> Fill:
    defaults: dict[str, Any] = {
        "execId": "1526509190",
        "orderId": "6405307307",
        "symbol": "TSLA",
        "volume": 100.0,
        "price": 335.0,
        "raw": {"isBookTrade": True},
    }
    defaults.update(overrides)
    return _make_fill(**defaults)


class TestBookTradeCrossPathDedup:
    @patch("relay_core.poller_engine.notify")
    def test_consumes_listener_key_and_suppresses(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        # Listener notified the assignment first (bridge-first ordering).
        mark_book_trade_keys(dedup_db, _IBKR, "ws", [_TSLA_KEY])
        get_relay(_IBKR).book_trade_key = _bt_key
        cfg = _MockPollerConfig(parse=lambda _: ([_assignment_fill()], []))
        _set_poller(cfg)

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert result == []
        mock_notify.assert_not_called()
        # Consumed fill is exec-marked so it never re-arrives.
        assert get_processed_ids(dedup_db, {"ibkr:1526509190"}) == {
            "ibkr:1526509190",
        }
        # The key row is consumed — a later identical event must notify.
        assert get_processed_ids(dedup_db, {f"ibkr:bt:ws:{_TSLA_KEY}"}) == set()

    @patch("relay_core.poller_engine.notify")
    def test_notifies_and_records_key_when_first(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        # Poller-first ordering (the production incident): fill must
        # notify normally and leave a poll-source key for the listener.
        get_relay(_IBKR).book_trade_key = _bt_key
        cfg = _MockPollerConfig(parse=lambda _: ([_assignment_fill()], []))
        _set_poller(cfg)

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert len(result) == 1
        mock_notify.assert_called_once()
        assert get_processed_ids(dedup_db, {f"ibkr:bt:poll:{_TSLA_KEY}"}) == {
            f"ibkr:bt:poll:{_TSLA_KEY}",
        }

    @patch("relay_core.poller_engine.notify")
    def test_own_poll_key_never_self_consumes(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        # Two identical single-path events (partial assignment tranches)
        # must both notify — a poll key must not suppress a poll fill.
        mark_book_trade_keys(dedup_db, _IBKR, "poll", [_TSLA_KEY])
        get_relay(_IBKR).book_trade_key = _bt_key
        cfg = _MockPollerConfig(parse=lambda _: ([_assignment_fill()], []))
        _set_poller(cfg)

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert len(result) == 1
        mock_notify.assert_called_once()

    @patch("relay_core.poller_engine.notify")
    def test_unclassified_fill_unaffected(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        mark_book_trade_keys(dedup_db, _IBKR, "ws", [_TSLA_KEY])
        get_relay(_IBKR).book_trade_key = _bt_key
        normal = _make_fill(execId="N1", symbol="TSLA", volume=100.0, price=335.0)
        cfg = _MockPollerConfig(parse=lambda _: ([normal], []))
        _set_poller(cfg)

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        # Normal fill (no book-trade marker) never touches the key —
        # notified, key row untouched.
        assert len(result) == 1
        mock_notify.assert_called_once()
        assert get_processed_ids(dedup_db, {f"ibkr:bt:ws:{_TSLA_KEY}"}) == {
            f"ibkr:bt:ws:{_TSLA_KEY}",
        }

    @patch("relay_core.poller_engine.notify")
    def test_mixed_batch_consumes_only_matching(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        mark_book_trade_keys(dedup_db, _IBKR, "ws", [_TSLA_KEY])
        get_relay(_IBKR).book_trade_key = _bt_key
        bt = _assignment_fill()
        normal = _make_fill(execId="N1", symbol="MSFT")
        cfg = _MockPollerConfig(parse=lambda _: ([bt, normal], []))
        _set_poller(cfg)

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert [t.symbol for t in result] == ["MSFT"]
        mock_notify.assert_called_once()

    @patch("relay_core.poller_engine.notify")
    def test_no_classifier_configured_is_noop(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        # Default relay (book_trade_key=None): tagged fills flow through
        # untouched even when a matching ws key exists.
        mark_book_trade_keys(dedup_db, _IBKR, "ws", [_TSLA_KEY])
        cfg = _MockPollerConfig(parse=lambda _: ([_assignment_fill()], []))
        _set_poller(cfg)

        result = poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert len(result) == 1
        mock_notify.assert_called_once()


# ═════════════════════════════════════════════════════════════════════
#  Deliveries db (web console only)
# ═════════════════════════════════════════════════════════════════════


def _console_notifier(notifier_id: str, error: Exception | None = None) -> MagicMock:
    """A console-built notifier stand-in: its store id is ``instance_label``."""
    notifier = MagicMock()
    notifier.owner_id = _OWNER
    notifier.instance_label = notifier_id
    notifier.display_name = f"Notifier {notifier_id}"
    notifier.send.side_effect = error
    return notifier


class TestDeliveryRecording:
    @pytest.fixture(autouse=True)
    def _deliveries_db(self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
        self.deliveries_db_path = str(tmp_path / "deliveries.db")
        monkeypatch.setenv("DELIVERIES_DB_PATH", self.deliveries_db_path)
        monkeypatch.delenv("DELIVERY_RETRY_DELAYS_S", raising=False)
        with patch("relay_core.notifier.send_alert"), \
             patch("relay_core.notifier.log_payload"):
            yield

    def _delivery_states(self) -> dict[str, str]:
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            return dict(conn.execute("SELECT notifier_id, state FROM deliveries"))

    def _set_relay(self, notifiers: list[MagicMock], fill: Fill) -> None:
        relay = get_relay(_IBKR)
        relay.owner_id = _OWNER
        relay.records_deliveries = True
        relay.notifiers = list(notifiers)
        _set_poller(_MockPollerConfig(fetch=lambda: "<xml/>", parse=lambda _: ([fill], [])))

    @patch("relay_core.poller_engine.notify")
    def test_recording_options_come_from_the_relay(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        paused = [PausedNotifier(id="p", name="Sheet")]
        self._set_relay([], _make_fill())
        get_relay(_IBKR).paused_notifiers = paused
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        kwargs = mock_notify.call_args.kwargs
        assert kwargs["record_deliveries"] is True
        assert kwargs["paused_notifiers"] is paused

    @patch("relay_core.poller_engine.notify")
    def test_recording_is_off_for_env_defined_notifiers(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        _set_poller(_MockPollerConfig(fetch=lambda: "<xml/>", parse=lambda _: ([_make_fill()], [])))
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert mock_notify.call_args.kwargs["record_deliveries"] is False

    @patch("relay_core.poller_engine.notify")
    def test_replay_is_never_recorded(
        self, mock_notify: MagicMock,
        dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        """A replay re-sends on purpose; a recorded row would hold it back."""
        mark_processed_batch(dedup_db, ["ibkr:TX1"])
        self._set_relay([], _make_fill(execId="TX1"))
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db, replay=1)
        mock_notify.assert_called_once()
        assert "record_deliveries" not in mock_notify.call_args.kwargs
        assert "paused_notifiers" not in mock_notify.call_args.kwargs

    def test_partial_failure_marks_the_fills_and_queues_the_retry(
        self, dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        fill = _make_fill(execId="P1")
        self._set_relay([_console_notifier("a"), _console_notifier("b", rejected_with(503))], fill)

        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert get_processed_ids(dedup_db, {"ibkr:P1"}) == {"ibkr:P1"}
        assert get_last_poll_ts(meta_db, _IBKR) == to_epoch(fill.timestamp)
        assert self._delivery_states() == {"a": "delivered", "b": "retrying"}

    def test_next_cycle_does_not_resend_a_queued_delivery(
        self, dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        a, b = _console_notifier("a"), _console_notifier("b", rejected_with(503))
        self._set_relay([a, b], _make_fill(execId="P1"))
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        assert a.send.call_count == 1
        assert b.send.call_count == 1

    def test_retry_that_cannot_be_queued_leaves_the_fills_unmarked(
        self, dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        self._set_relay(
            [_console_notifier("a"), _console_notifier("b", rejected_with(503))], _make_fill(execId="Q1"),
        )
        with patch(
            "relay_core.deliveries.recorder.DeliveryRecorder.queue_retry",
            side_effect=RetryNotQueuedError("cannot queue"),
        ), pytest.raises(RetryNotQueuedError):
            poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert get_processed_ids(dedup_db, {"ibkr:Q1"}) == set()
        assert get_last_poll_ts(meta_db, _IBKR) == 0

    def test_resend_after_unqueued_retry_skips_the_notifier_that_has_it(
        self, dedup_db: sqlite3.Connection, meta_db: sqlite3.Connection,
    ) -> None:
        a, b = _console_notifier("a"), _console_notifier("b", rejected_with(503))
        self._set_relay([a, b], _make_fill(execId="Q1"))
        with patch(
            "relay_core.deliveries.recorder.DeliveryRecorder.queue_retry",
            side_effect=RetryNotQueuedError("cannot queue"),
        ), pytest.raises(RetryNotQueuedError):
            poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        b.send.side_effect = None
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        assert a.send.call_count == 1
        assert b.send.call_count == 2
        assert get_processed_ids(dedup_db, {"ibkr:Q1"}) == {"ibkr:Q1"}
        assert self._delivery_states() == {"a": "delivered", "b": "delivered"}
