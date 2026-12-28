"""The sample trades of a preview are what this adapter makes of their ``raw``.

A user writes code against these samples. When the adapter changes what it
puts in ``raw``, or a sample has a typo, the code would work in the preview
and fail on a real trade.
"""

import copy
import unittest
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from relay_core.console.sandbox_code.sample_trades import SAMPLE_TRADES, SampleTrade
from relays.ibkr import _map_fill
from shared import Trade, aggregate_fills

from .bridge_models import WsFillEnvelope
from .flex_parser import _ATTR_ALIASES, parse_fills

_ACCOUNT_TIMEZONE = ZoneInfo("America/New_York")

# The attributes of an Activity Flex <Trade>, by the name ``raw`` has for them.
_ACTIVITY_FLEX_ATTRIBUTES = {
    canonical: attribute for attribute, canonical in _ATTR_ALIASES.items()
    if attribute in {
        "ibCommission", "ibCommissionCurrency", "ibOrderID", "tradePrice", "ibExecID",
        "transactionID",
    }
}


def _samples_from(source: str) -> list[SampleTrade]:
    return [
        sample for sample in SAMPLE_TRADES
        if sample.user_code_input.broker == "ibkr"
        and sample.user_code_input.trade.source == source
    ]


def _parse_flex(raw: dict[str, object]) -> Trade:
    """Return the trade the adapter makes of a Flex report with one <Trade> element."""
    report = ET.Element("FlexQueryResponse")
    ET.SubElement(report, "Trade", {
        _ACTIVITY_FLEX_ATTRIBUTES.get(name, name): str(value) for name, value in raw.items()
    })
    fills, errors = parse_fills(ET.tostring(report, encoding="unicode"), tz=_ACCOUNT_TIMEZONE)
    if errors:
        raise AssertionError(errors)
    [trade] = aggregate_fills(fills)
    return trade


class TestSampleTrades(unittest.TestCase):
    def test_flex_samples(self) -> None:
        samples = _samples_from("flex")
        self.assertEqual([sample.name for sample in samples], ["stock_buy", "option"])
        for sample in samples:
            with self.subTest(sample.name):
                trade = sample.user_code_input.trade
                self.assertEqual(_parse_flex(trade.raw), trade)

    def test_bridge_sample_with_two_fills(self) -> None:
        [sample] = _samples_from("commissionReportEvent")
        trade = sample.user_code_input.trade
        second = copy.deepcopy(trade.raw)
        second["fill"]["execution"].update(
            execId="0000abcd.00000002.02.01", time="2026-01-06T15:45:11+00:00",
            shares=2.0, price=101.5,
        )
        second["fill"]["commissionReport"].update(commission=0.35)
        fills = [
            _map_fill(WsFillEnvelope.model_validate(envelope), _ACCOUNT_TIMEZONE)
            for envelope in (trade.raw, second)
        ]
        self.assertEqual(aggregate_fills(fills), [trade])


if __name__ == "__main__":
    unittest.main()
