"""Unit tests for the latest trades of one owner's relays, on a real file."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from relay_core.deliveries import latest_trades as latest_trades_module
from relay_core.deliveries.latest_trades import (
    MAX_TRADE_BYTES,
    OwnedLatestTrades,
    TradeTooLargeError,
    trade_place,
)
from relay_core.deliveries.store import connect
from relay_core.encryption.stored_value import encrypt_value
from relay_core.encryption.test_support import TEST_KEY
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import BuySell, Source, Trade

_IBKR, _KRAKEN = RelayId("ibkr"), RelayId("kraken")
_OWNER, _OTHER_OWNER = OwnerId("a" * 32), OwnerId("b" * 32)

_ACCOUNT = "UXXXXXXX"


def _trade(order_id: str = "ORD1", *, source: Source = "flex", **raw: Any) -> Trade:
    return Trade(
        source=source, symbol="AAPL", assetClass="equity", side=BuySell.SELL,
        volume=1, price=100, cost=100, fee=0, orderId=order_id,
        timestamp="2026-01-02T10:00:00", execIds=["TX1"], fillCount=1,
        raw={"accountId": _ACCOUNT, **raw},
    )


class _LatestTradesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "deliveries.sqlite"
        context = connect(str(self.db_path))
        self.conn: sqlite3.Connection = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.owned = OwnedLatestTrades(self.conn, _OWNER)

    def _record(
        self,
        trade: Trade,
        executed_at: int = 100,
        *,
        relay_id: RelayId = _IBKR,
        is_made_up: bool = False,
        owner_id: OwnerId = _OWNER,
    ) -> bool:
        return OwnedLatestTrades(self.conn, owner_id).record_trade(
            relay_id, trade, executed_at=executed_at, is_made_up=is_made_up,
        )

    def _order_ids(self, owner_id: OwnerId = _OWNER) -> list[str]:
        return [
            latest.trade.orderId
            for latest in OwnedLatestTrades(self.conn, owner_id).list_latest_trades()
        ]


class TestWhichTradeIsKept(_LatestTradesTestCase):
    def test_trade_reads_back_as_it_was(self) -> None:
        trade = _trade(nested={"list": [1, 2.5, None, "é"]})
        self._record(trade, 123)
        [latest] = self.owned.list_latest_trades()
        self.assertEqual(latest.trade, trade)
        self.assertEqual((latest.relay_id, latest.executed_at), (_IBKR, 123))
        self.assertFalse(latest.is_made_up)

    def test_later_trade_replaces_an_earlier_one_and_not_the_other_way_round(self) -> None:
        self.assertTrue(self._record(_trade("second"), 200))
        self.assertFalse(self._record(_trade("first"), 199))
        self.assertEqual(self._order_ids(), ["second"])
        self.assertTrue(self._record(_trade("third"), 201))
        self.assertEqual(self._order_ids(), ["third"])

    def test_trade_of_the_same_time_replaces(self) -> None:
        self._record(_trade("one"), 200)
        self._record(_trade("two"), 200)
        self.assertEqual(self._order_ids(), ["two"])

    def test_one_per_relay_and_source_newest_first(self) -> None:
        self._record(_trade("a"), 100)
        self._record(_trade("b", source="commissionReportEvent"), 300)
        self._record(_trade("c", source="ws_execution"), 200, relay_id=_KRAKEN)
        self.assertEqual(self._order_ids(), ["b", "c", "a"])

    def test_real_trade_always_replaces_a_made_up_one(self) -> None:
        self._record(_trade("made up"), 900, is_made_up=True)
        self.assertTrue(self.owned.list_latest_trades()[0].is_made_up)
        self.assertTrue(self._record(_trade("real"), 100))
        self.assertEqual(self._order_ids(), ["real"])
        self.assertFalse(self.owned.list_latest_trades()[0].is_made_up)

    def test_made_up_trade_never_replaces_a_real_one(self) -> None:
        self._record(_trade("real"), 100)
        self.assertFalse(self._record(_trade("made up"), 900, is_made_up=True))
        self.assertEqual(self._order_ids(), ["real"])

    def test_later_made_up_trade_replaces_a_made_up_one(self) -> None:
        self._record(_trade("one"), 100, is_made_up=True)
        self._record(_trade("two"), 200, is_made_up=True)
        self.assertEqual(self._order_ids(), ["two"])


class TestSizeLimit(_LatestTradesTestCase):
    def _trade_of(self, size: int, character: str = "x") -> Trade:
        """A trade of exactly *size* bytes, as a request to the sandbox counts them."""
        def size_of(trade: Trade) -> int:
            return len(json.dumps(json.loads(trade.model_dump_json())))

        character_size = len(json.dumps(character)) - 2
        room = size - size_of(_trade("large", text=""))
        count, rest = divmod(room, character_size)
        trade = _trade("large", text=character * count + "x" * rest)
        self.assertEqual(size_of(trade), size)
        return trade

    def test_trade_over_the_limit_leaves_the_earlier_one(self) -> None:
        self._record(_trade("earlier"), 100)
        with self.assertRaises(TradeTooLargeError):
            self._record(self._trade_of(MAX_TRADE_BYTES + 1), 200)
        self.assertEqual(self._order_ids(), ["earlier"])

    def test_trade_at_the_limit_is_kept(self) -> None:
        self.assertTrue(self._record(self._trade_of(MAX_TRADE_BYTES)))

    def test_characters_count_with_their_escapes(self) -> None:
        """6 bytes in a request for one that takes 2 in UTF-8."""
        self.assertTrue(self._record(self._trade_of(MAX_TRADE_BYTES, "é"), 100))
        with self.assertRaises(TradeTooLargeError):
            self._record(self._trade_of(MAX_TRADE_BYTES + 6, "é"), 200)


class TestSetting(_LatestTradesTestCase):
    def test_on_until_turned_off(self) -> None:
        self.assertEqual(self.owned.find_relays_keeping_none(), set())
        self.assertTrue(self._record(_trade()))

    def test_turning_off_deletes_the_trades_of_that_relay_only(self) -> None:
        self._record(_trade("a"), 100)
        self._record(_trade("b", source="commissionReportEvent"), 200)
        self._record(_trade("c"), 300, relay_id=_KRAKEN)
        self._record(_trade("d"), 400, owner_id=_OTHER_OWNER)
        self.owned.set_keeps_latest_trade(_IBKR, False)
        self.assertEqual(self.owned.find_relays_keeping_none(), {_IBKR})
        self.assertEqual(self._order_ids(), ["c"])
        self.assertEqual(self._order_ids(_OTHER_OWNER), ["d"])

    def test_nothing_is_kept_while_off(self) -> None:
        self.owned.set_keeps_latest_trade(_IBKR, False)
        self.assertFalse(self._record(_trade()))
        self.assertFalse(self._record(_trade(), is_made_up=True))
        self.assertEqual(self._order_ids(), [])
        # Another owner's relay of the same id has its own setting.
        self.assertTrue(self._record(_trade(), owner_id=_OTHER_OWNER))

    def test_turning_on_again_keeps_the_next_trade(self) -> None:
        self.owned.set_keeps_latest_trade(_IBKR, False)
        self.owned.set_keeps_latest_trade(_IBKR, True)
        self.assertEqual(self.owned.find_relays_keeping_none(), set())
        self.assertTrue(self._record(_trade()))

    def test_turned_off_while_a_trade_is_being_recorded_leaves_nothing(self) -> None:
        """The owner's change commits between the start of a recording and its write."""
        def turn_off_then_encrypt(*args: Any) -> str:
            with connect(str(self.db_path)) as other:
                OwnedLatestTrades(other, _OWNER).set_keeps_latest_trade(_IBKR, False)
            return encrypt_value(*args)

        with patch.object(latest_trades_module, "encrypt_value", turn_off_then_encrypt):
            self.assertFalse(self._record(_trade()))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM latest_trades").fetchone(), (0,),
        )

    def test_failure_while_turning_off_changes_nothing(self) -> None:
        self._record(_trade())
        self.conn.execute(
            "CREATE TEMP TRIGGER refuse BEFORE DELETE ON latest_trades"
            " BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        with self.assertRaises(sqlite3.Error):
            self.owned.set_keeps_latest_trade(_IBKR, False)
        self.assertEqual(self.owned.find_relays_keeping_none(), set())
        self.assertEqual(self._order_ids(), ["ORD1"])


class TestDeletedTrade(_LatestTradesTestCase):
    """A trade that is deleted or replaced is overwritten in the file."""

    def test_is_not_left_in_the_file(self) -> None:
        def replace(owned: OwnedLatestTrades) -> None:
            owned.record_trade(_IBKR, _trade(), executed_at=200, is_made_up=False)

        def turn_off(owned: OwnedLatestTrades) -> None:
            owned.set_keeps_latest_trade(_IBKR, False)

        def delete_other_relays(owned: OwnedLatestTrades) -> None:
            owned.delete_trades_of_other_relays([])

        for change in (replace, turn_off, delete_other_relays):
            with self.subTest(change.__name__):
                self.owned.set_keeps_latest_trade(_IBKR, True)
                # Longer than the trade that replaces it.
                self._record(_trade(note="x" * 1000))
                (stored,) = self.conn.execute("SELECT trade FROM latest_trades").fetchone()
                self.assertTrue(self._is_in_the_file(stored))
                # A connection of its own, as in the relay: overwriting is
                # turned on per connection.
                with connect(str(self.db_path)) as conn:
                    change(OwnedLatestTrades(conn, _OWNER))
                self.assertFalse(self._is_in_the_file(stored))
                self.owned.delete_trades_of_other_relays([])

    def _is_in_the_file(self, stored: str) -> bool:
        """Whether any part of it is there."""
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        content = self.db_path.read_bytes()
        return any(
            stored[start:start + 40].encode() in content
            for start in range(60, len(stored) - 40, 40)
        )


class TestStoredTrade(_LatestTradesTestCase):
    def test_nothing_of_it_is_readable_in_the_file(self) -> None:
        self._record(_trade())
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        content = self.db_path.read_bytes()
        for value in (_ACCOUNT, "AAPL", "ORD1"):
            self.assertNotIn(value.encode(), content)

    def test_one_moved_to_another_place_is_left_out_and_logged_by_its_id(self) -> None:
        self._record(_trade("mine"), 100)
        self._record(_trade("theirs", source="commissionReportEvent"), owner_id=_OTHER_OWNER)
        self.conn.execute(
            "UPDATE latest_trades SET owner_id = ? WHERE owner_id = ?", (_OWNER, _OTHER_OWNER),
        )
        self.conn.commit()
        with self.assertLogs("deliveries.latest_trades", level="ERROR") as logs:
            self.assertEqual(self._order_ids(), ["mine"])
        [line] = logs.output
        self.assertIn("[ibkr] The latest trade from commissionReportEvent", line)

    def test_one_moved_to_another_relay_or_source_is_left_out(self) -> None:
        for column, value in (("relay_id", "kraken"), ("source", "commissionReportEvent")):
            with self.subTest(column):
                self._record(_trade())
                self.conn.execute(f"UPDATE latest_trades SET {column} = ?", (value,))
                self.conn.commit()
                with self.assertLogs("deliveries.latest_trades", level="ERROR"):
                    self.assertEqual(self._order_ids(), [])
                self.owned.delete_trades_of_other_relays([])

    def test_one_that_is_no_trade_is_left_out_and_not_quoted_in_the_log(self) -> None:
        self._record(_trade())
        self.conn.execute("UPDATE latest_trades SET trade = ?", (encrypt_value(
            json.dumps({"symbol": 1, "raw": _ACCOUNT}), trade_place(_OWNER, _IBKR, "flex"),
            TEST_KEY,
        ),))
        self.conn.commit()
        with self.assertLogs("deliveries.latest_trades", level="ERROR") as logs:
            self.assertEqual(self._order_ids(), [])
        self.assertIn("ValidationError", logs.output[0])
        self.assertNotIn(_ACCOUNT, logs.output[0])

    def test_repr_of_a_latest_trade_holds_nothing_of_it(self) -> None:
        self._record(_trade())
        self.assertNotIn(_ACCOUNT, repr(self.owned.list_latest_trades()))


class TestRelaysNoLongerLoaded(_LatestTradesTestCase):
    def test_their_trades_go_and_their_setting_stays(self) -> None:
        gone = RelayId("gone")
        for relay_id in (_IBKR, _KRAKEN, gone):
            self._record(_trade(relay_id), relay_id=relay_id)
        self._record(_trade("theirs"), relay_id=gone, owner_id=_OTHER_OWNER)
        self.owned.set_keeps_latest_trade(gone, True)
        self.owned.set_keeps_latest_trade(_KRAKEN, False)
        self.assertEqual(self.owned.delete_trades_of_other_relays([_IBKR]), 1)
        self.assertEqual(self._order_ids(), ["ibkr"])
        self.assertEqual(self.owned.find_relays_keeping_none(), {_KRAKEN})
        self.assertEqual(self._order_ids(_OTHER_OWNER), ["theirs"])

    def test_no_relay_loaded(self) -> None:
        self._record(_trade())
        self.assertEqual(self.owned.delete_trades_of_other_relays([]), 1)


class TestAnotherOwner(_LatestTradesTestCase):
    def test_reads_and_changes_nothing_of_the_owner(self) -> None:
        self._record(_trade())
        others = OwnedLatestTrades(self.conn, _OTHER_OWNER)
        self.assertEqual(others.list_latest_trades(), [])
        others.set_keeps_latest_trade(_IBKR, False)
        others.delete_trades_of_other_relays([])
        self.assertEqual(self._order_ids(), ["ORD1"])
        self.assertEqual(self.owned.find_relays_keeping_none(), set())


if __name__ == "__main__":
    unittest.main()
