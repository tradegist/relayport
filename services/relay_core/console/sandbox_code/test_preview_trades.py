"""Unit tests for the choice of the trades a preview runs on."""

import unittest

from relay_core.console.sandbox_code.preview_trades import select_preview_trades
from relay_core.console.sandbox_code.sample_trades import SAMPLE_TRADES
from relay_core.console.test_support import make_relay
from relay_core.deliveries.latest_trades import MAX_TRADE_BYTES, LatestTrade, _to_limited_json
from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.client import UserCodeInput, _build_request
from relay_core.user_code_sandbox.limits import MAX_CODE_BYTES, MAX_REQUEST_BYTES, MAX_TRADES
from shared import BuySell, Trade

_IBKR, _KRAKEN = RelayId("ibkr"), RelayId("kraken")
_RELAYS = {_IBKR: make_relay("ibkr"), _KRAKEN: make_relay("kraken")}
_SAMPLE_NAMES = ["stock_buy", "stock_sell", "option", "crypto"]


def _latest(order_id: str, relay_id: RelayId = _IBKR, text: str = "") -> LatestTrade:
    return LatestTrade(relay_id=relay_id, executed_at=100, is_made_up=False, trade=Trade(
        source="flex", symbol="AAPL", assetClass="equity", side=BuySell.BUY,
        volume=1, price=100, cost=100, fee=0, orderId=order_id,
        timestamp="2026-01-02T10:00:00", execIds=["TX1"], fillCount=1, raw={"text": text},
    ))


class TestSelectPreviewTrades(unittest.TestCase):
    def _order_ids(
        self, latest_trades: list[LatestTrade], chosen: set[RelayId] | None = None,
    ) -> list[str]:
        """The latest trades selected, after the samples."""
        trades = select_preview_trades(latest_trades, _RELAYS, chosen).trades
        self.assertEqual([trade.sample_name for trade in trades[:4]], _SAMPLE_NAMES)
        self.assertEqual({trade.sample_name for trade in trades[4:]} - {None}, set())
        return [trade.user_code_input.trade.orderId for trade in trades[4:]]

    def test_samples_first_then_the_latest_trades_in_their_order(self) -> None:
        self.assertEqual(self._order_ids([]), [])
        self.assertEqual(self._order_ids([_latest("b", _KRAKEN), _latest("a")]), ["b", "a"])

    def test_chosen_relays_only(self) -> None:
        latest_trades = [_latest("a"), _latest("b", _KRAKEN)]
        self.assertEqual(self._order_ids(latest_trades, {_KRAKEN}), ["b"])
        self.assertEqual(self._order_ids(latest_trades, set()), [])

    def test_relay_that_does_not_run_selects_nothing(self) -> None:
        gone = RelayId("gone")
        self.assertEqual(self._order_ids([_latest("a", gone)]), [])
        self.assertEqual(self._order_ids([_latest("a", gone)], {gone}), [])

    def test_oldest_are_left_out_and_counted_when_they_do_not_fit(self) -> None:
        latest_trades = [_latest(str(number)) for number in range(24)]
        selection = select_preview_trades(latest_trades, _RELAYS, None)
        self.assertEqual(len(selection.trades), MAX_TRADES)
        self.assertEqual(selection.trades[-1].user_code_input.trade.orderId, "20")
        self.assertEqual(selection.left_out_count, 3)
        self.assertEqual(
            select_preview_trades(latest_trades[:21], _RELAYS, None).left_out_count, 0,
        )

    def test_code_reads_the_broker_and_id_of_the_relay(self) -> None:
        [*_, trade] = select_preview_trades([_latest("a", _KRAKEN)], _RELAYS, None).trades
        fields = trade.user_code_input.to_fields()
        self.assertEqual((fields["broker"], fields["relayId"]), ("kraken", "kraken"))


class TestLargestPreviewFitsInOneRequest(unittest.TestCase):
    def test_as_many_trades_as_fit_each_at_the_limit_with_the_longest_code(self) -> None:
        empty = _latest("a").trade
        room = MAX_TRADE_BYTES - len(_to_limited_json(empty))
        largest = _latest("a", text="x" * room).trade
        self.assertEqual(len(_to_limited_json(largest)), MAX_TRADE_BYTES)
        inputs = [
            UserCodeInput(trade=largest, broker="ibkr", relay_id=RelayId("r" * 64)),
        ] * MAX_TRADES
        # A control character is one byte of the code and six of the request.
        request = _build_request("\x01" * MAX_CODE_BYTES, inputs, "preview")
        self.assertLess(len(request), MAX_REQUEST_BYTES)


class TestSamples(unittest.TestCase):
    def test_no_sample_holds_what_could_be_someones(self) -> None:
        for sample in SAMPLE_TRADES:
            trade_json = sample.user_code_input.trade.model_dump_json()
            with self.subTest(sample.name):
                self.assertNotIn("@", trade_json)
                if sample.user_code_input.broker == "ibkr":
                    self.assertIn("UXXXXXXX", trade_json)


if __name__ == "__main__":
    unittest.main()
