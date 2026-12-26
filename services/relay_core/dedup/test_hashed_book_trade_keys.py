"""Unit tests for book-trade dedup keys stored as keyed hashes."""

import sqlite3
from pathlib import Path

import pytest

from relay_core.dedup import consume_book_trade_keys, init_db, mark_book_trade_keys
from relay_core.dedup.hashed_book_trade_keys import (
    has_plaintext_book_trade_keys,
    hash_book_trade_key,
    hash_stored_book_trade_keys,
    with_hashed_book_trade_key,
)
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY
from relay_core.relay_id import RelayId
from shared import BuySell, Fill

_IBKR = RelayId("ibkr")
_SECOND_RELAY = RelayId("3f9c2a7d")
_KEY = "UXXXXXXX:AAPL:BUY:100"

_FILL = Fill(
    source="flex", symbol="AAPL", assetClass="equity", side=BuySell.BUY,
    volume=1.0, price=100.0, cost=100.0, fee=0.0,
    execId="TX1", orderId="ORD1", timestamp="2025-04-03T10:00:00", raw={},
)


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return init_db(tmp_path / "fills.db")


def _rows(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT exec_id, processed_at FROM processed_fills").fetchall())


def test_hash_depends_on_the_key_the_relay_and_the_encryption_key() -> None:
    hashed = hash_book_trade_key(_IBKR, _KEY, TEST_KEY)
    assert hashed == hash_book_trade_key(_IBKR, _KEY, TEST_KEY)
    assert hashed.startswith("h1:")
    assert "UXXXXXXX" not in hashed
    assert len({
        hashed,
        hash_book_trade_key(_IBKR, _KEY + "0", TEST_KEY),
        hash_book_trade_key(_SECOND_RELAY, _KEY, TEST_KEY),
        hash_book_trade_key(_IBKR, _KEY, OTHER_KEY),
    }) == 4


def test_wrapped_builder_hashes_a_key_and_keeps_none() -> None:
    build = with_hashed_book_trade_key(lambda _fill: _KEY, _IBKR, TEST_KEY)
    assert build(_FILL) == hash_book_trade_key(_IBKR, _KEY, TEST_KEY)
    assert with_hashed_book_trade_key(lambda _fill: None, _IBKR, TEST_KEY)(_FILL) is None


def test_stored_rows_are_replaced_and_still_consumable(conn: sqlite3.Connection) -> None:
    """A trade the listener sent before the change is still not sent by the poller."""
    mark_book_trade_keys(conn, _IBKR, "ws", [_KEY])
    conn.execute(
        "UPDATE processed_fills SET processed_at = datetime('now', '-1 hour')",
    )
    conn.commit()
    [before] = _rows(conn).values()
    assert has_plaintext_book_trade_keys(conn)

    assert hash_stored_book_trade_keys(conn, TEST_KEY) == 1

    assert not has_plaintext_book_trade_keys(conn)
    hashed = hash_book_trade_key(_IBKR, _KEY, TEST_KEY)
    assert _rows(conn) == {f"ibkr:bt:ws:{hashed}": before}
    assert consume_book_trade_keys(conn, _IBKR, "poll", [("TX1", hashed)]) == {"TX1"}


def test_newer_time_wins_when_the_hashed_row_exists(conn: sqlite3.Connection) -> None:
    hashed_id = f"ibkr:bt:ws:{hash_book_trade_key(_IBKR, _KEY, TEST_KEY)}"
    for plaintext_time, hashed_time in (("2026-01-02", "2026-01-01"), ("2026-01-01", "2026-01-02")):
        conn.execute("DELETE FROM processed_fills")
        conn.executemany(
            "INSERT INTO processed_fills (exec_id, processed_at) VALUES (?, ?)",
            [(f"ibkr:bt:ws:{_KEY}", plaintext_time), (hashed_id, hashed_time)],
        )
        conn.commit()
        hash_stored_book_trade_keys(conn, TEST_KEY)
        assert _rows(conn) == {hashed_id: "2026-01-02"}


def test_rows_of_every_relay_are_replaced_and_no_other_row(conn: sqlite3.Connection) -> None:
    mark_book_trade_keys(conn, _IBKR, "ws", [_KEY])
    mark_book_trade_keys(conn, _SECOND_RELAY, "poll", [_KEY])
    exec_ids = {"ibkr:TX1", "ibkr:0000:bt:ws:1", "kraken:T:bt"}
    conn.executemany(
        "INSERT INTO processed_fills (exec_id) VALUES (?)", [(exec_id,) for exec_id in exec_ids],
    )
    conn.commit()
    assert hash_stored_book_trade_keys(conn, TEST_KEY) == 2
    assert set(_rows(conn)) == exec_ids | {
        f"ibkr:bt:ws:{hash_book_trade_key(_IBKR, _KEY, TEST_KEY)}",
        f"3f9c2a7d:bt:poll:{hash_book_trade_key(_SECOND_RELAY, _KEY, TEST_KEY)}",
    }
