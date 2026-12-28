"""One run of a user's code on the trades of a preview.

Everything here blocks: it runs in a thread of the previews' own queue.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from relay_core.console.models import (
    PreviewedTrade,
    SandboxCodeError,
    SandboxCodePreviewResponse,
    SandboxCodePreviewResult,
)
from relay_core.deliveries.latest_trades import LatestTrade, OwnedLatestTrades
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.client import run_user_code
from relay_core.user_code_sandbox.reply import SheetRow, SheetRowError, UserCodeError

from .preview_trades import PreviewTrade, select_preview_trades

if TYPE_CHECKING:
    from relay_core import BrokerRelay


@dataclass(frozen=True, slots=True)
class StoredLatestTrades:
    """What is stored of an owner's latest trades."""

    latest_trades: list[LatestTrade]
    # The relays for which the owner turned the keeping off.
    relays_keeping_none: set[RelayId]


def load_latest_trades(owner_id: OwnerId) -> StoredLatestTrades:
    with connect_deliveries_db() as conn:
        owned = OwnedLatestTrades(conn, owner_id)
        return StoredLatestTrades(
            latest_trades=owned.list_latest_trades(),
            relays_keeping_none=owned.find_relays_keeping_none(),
        )


def run_preview(
    owner_id: OwnerId,
    sandbox_code: str,
    relays: Mapping[RelayId, "BrokerRelay"],
    chosen_relay_ids: Collection[RelayId] | None,
) -> SandboxCodePreviewResponse:
    """Run *sandbox_code* on the samples and the owner's latest trades.

    A failure of the code is part of the answer. *relays* and
    *chosen_relay_ids*: see ``select_preview_trades``.

    Raises:
        SandboxError: When the container gave no usable answer.
        sqlite3.Error, OSError: When the deliveries db cannot be read.
    """
    selection = select_preview_trades(
        load_latest_trades(owner_id).latest_trades, relays, chosen_relay_ids,
    )
    try:
        outcomes = run_user_code(
            sandbox_code, [trade.user_code_input for trade in selection.trades], kind="preview",
        )
    except UserCodeError as exc:
        return SandboxCodePreviewResponse(
            results=[],
            error=SandboxCodeError(message=str(exc), line=exc.line),
            leftOutTradeCount=selection.left_out_count,
        )
    return SandboxCodePreviewResponse(
        results=[
            _to_result(trade, outcome)
            for trade, outcome in zip(selection.trades, outcomes, strict=True)
        ],
        error=None,
        leftOutTradeCount=selection.left_out_count,
    )


def _to_result(
    preview_trade: PreviewTrade, outcome: SheetRow | SheetRowError,
) -> SandboxCodePreviewResult:
    user_code_input = preview_trade.user_code_input
    trade = user_code_input.trade
    return SandboxCodePreviewResult(
        trade=PreviewedTrade(
            sampleName=preview_trade.sample_name,
            isMadeUp=preview_trade.is_made_up,
            relayId=user_code_input.relay_id,
            broker=user_code_input.broker,
            source=trade.source,
            symbol=trade.symbol,
            timestamp=trade.timestamp,
            fillCount=trade.fillCount,
        ),
        cells=outcome.cells if isinstance(outcome, SheetRow) else None,
        error=(
            SandboxCodeError(message=outcome.message, line=outcome.line)
            if isinstance(outcome, SheetRowError) else None
        ),
    )
