"""Which trades a preview runs the user's code on, and in what order."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from relay_core.console.models import SampleTradeName
from relay_core.deliveries.latest_trades import LatestTrade
from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.client import UserCodeInput
from relay_core.user_code_sandbox.limits import MAX_TRADES

from .sample_trades import SAMPLE_TRADES

if TYPE_CHECKING:
    from relay_core import BrokerRelay


@dataclass(frozen=True, slots=True)
class PreviewTrade:
    user_code_input: UserCodeInput
    # None for a latest trade.
    sample_name: SampleTradeName | None
    is_made_up: bool


@dataclass(frozen=True, slots=True)
class PreviewTradeSelection:
    trades: list[PreviewTrade]
    # The oldest latest trades, which do not fit in one run.
    left_out_count: int


def select_preview_trades(
    latest_trades: Sequence[LatestTrade],
    relays: Mapping[RelayId, "BrokerRelay"],
    chosen_relay_ids: Collection[RelayId] | None,
) -> PreviewTradeSelection:
    """Return the samples, then the latest trades of the chosen relays, newest first.

    *latest_trades* is in that order already. *relays* are the running relays
    of the owner; *chosen_relay_ids* None means all of them. An id that is not
    one of theirs selects nothing.
    """
    selected = [
        PreviewTrade(sample.user_code_input, sample.name, is_made_up=False)
        for sample in SAMPLE_TRADES
    ]
    chosen = [
        PreviewTrade(
            UserCodeInput(
                trade=latest.trade, broker=relays[latest.relay_id].broker,
                relay_id=latest.relay_id,
            ),
            sample_name=None,
            is_made_up=latest.is_made_up,
        )
        for latest in latest_trades
        if latest.relay_id in relays
        and (chosen_relay_ids is None or latest.relay_id in chosen_relay_ids)
    ]
    places_left = MAX_TRADES - len(selected)
    return PreviewTradeSelection(
        trades=[*selected, *chosen[:places_left]],
        left_out_count=max(0, len(chosen) - places_left),
    )
