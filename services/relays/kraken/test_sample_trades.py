"""The sample trade of a preview is what this adapter makes of its ``raw``.

A user writes code against it: see the same test of the IBKR adapter.
"""

import unittest
from typing import cast

from relay_core.console.sandbox_code.sample_trades import SAMPLE_TRADES
from shared import aggregate_fills

from .kraken_types import KrakenWsExecution
from .ws_parser import parse_executions


class TestSampleTrades(unittest.TestCase):
    def test_crypto_sample(self) -> None:
        [sample] = [
            sample for sample in SAMPLE_TRADES if sample.user_code_input.broker == "kraken"
        ]
        trade = sample.user_code_input.trade
        fills, errors = parse_executions({
            "channel": "executions", "type": "update",
            "data": [cast(KrakenWsExecution, trade.raw)],
        })
        self.assertEqual(errors, [])
        self.assertEqual(aggregate_fills(fills), [trade])


if __name__ == "__main__":
    unittest.main()
