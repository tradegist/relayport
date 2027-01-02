"""The rows of a part: the user's code run for each of its trades."""

from collections.abc import Sequence

from relay_core.deliveries.trade_queue.code_error import build_code_error
from relay_core.deliveries.trade_queue.code_runs import run_code_for_delivery
from relay_core.deliveries.trade_queue.code_turns import CodeTurnNotTakenError
from relay_core.owner_id import OwnerId
from relay_core.user_code_sandbox.client import (
    SandboxBusyError,
    SandboxError,
    SandboxTooSlowError,
    SandboxUnreachableError,
    UserCodeInput,
    UserCodeRequestError,
)
from relay_core.user_code_sandbox.reply import Cell, SheetRowError, UserCodeError, UserCodeFailure

from ..queued_notifier import (
    OUT_OF_TIME_REASON,
    PartMustWaitError,
    QueuedSendError,
    QueuedTrade,
)

# How long a part of the queue waits for its owner's turn in the sandbox.
_TURN_WAIT_LIMIT_S = 30.0
# What a run with a limited time keeps for itself, whatever it waited for its
# turn. The rest can go to the wait: another user's run can last 10 seconds, and
# a turn that does not come fails the send.
_LIMITED_RUN_RESERVE_S = 2.0
# When it did not come, or too many runs wait in the container.
_NO_TURN_DELAY_S = 5.0

_FAILURE_REASONS: dict[UserCodeFailure, str] = {
    "syntax_error": "The code does not parse",
    "timed_out": "The code ran out of time",
    "crashed": "The code crashed",
}


def build_rows(
    code: str,
    trades: Sequence[QueuedTrade],
    *,
    owner_id: OwnerId,
    notifier_id: str,
    limit_s: float | None,
    saves_last_code_error: bool,
) -> list[list[Cell]]:
    """Run *code* for *trades* and return one row for each, in order.

    With *saves_last_code_error*, a failure of the code carries its error. Without,
    it carries the short reason only, and the error is dropped here.

    Raises:
        PartMustWaitError: The code did not run: it was not its turn.
        QueuedSendError: Any other failure, with the outcome ``not_sent``.
    """
    try:
        results = run_code_for_delivery(
            code,
            [
                UserCodeInput(trade=queued.trade, broker=queued.broker, relay_id=queued.relay_id)
                for queued in trades
            ],
            owner_id=owner_id,
            notifier_id=notifier_id,
            turn_wait_limit_s=(
                _TURN_WAIT_LIMIT_S if limit_s is None else _limited_turn_wait_s(limit_s)
            ),
            total_limit_s=limit_s,
        )
    except (CodeTurnNotTakenError, SandboxBusyError):
        raise PartMustWaitError(_NO_TURN_DELAY_S, waits_for_code_turn=True) from None
    except UserCodeError as exc:
        raise QueuedSendError(
            "The user's code failed", reason=_FAILURE_REASONS[exc.failure],
            outcome="not_sent", cause="code",
            code_error=build_code_error(
                code, what_failed=_FAILURE_REASONS[exc.failure], message=str(exc), line=exc.line,
            ) if saves_last_code_error else None,
            counts_towards_pause=True,
        ) from None
    except UserCodeRequestError:
        # The code was checked when it was saved, so the trades are too large.
        raise QueuedSendError(
            "The trades do not fit in one run", reason="The trade is too large",
            outcome="not_sent", cause="trade",
            owner_detail="This trade is too large for the code to read",
        ) from None
    except SandboxError as exc:
        if limit_s is not None and isinstance(exc, SandboxTooSlowError):
            # The relay hung up when the limited time ended, which is sooner
            # than the container stops a run: nothing says that it failed.
            raise QueuedSendError(
                "The code did not end within the limited time", reason=OUT_OF_TIME_REASON,
                outcome="not_sent", cause="destination",
                owner_detail="The code did not end in the time there was to write the row",
            ) from None
        raise QueuedSendError(
            str(exc), reason=_describe_sandbox_error(exc),
            outcome="not_sent", cause="server",
            owner_detail="The sandbox that runs the code did not answer",
        ) from None
    rows: list[list[Cell]] = []
    for queued, result in zip(trades, results, strict=False):
        if isinstance(result, SheetRowError):
            raise QueuedSendError(
                "The user's code failed for a trade", reason="The code failed for a trade",
                outcome="not_sent", cause="trade",
                code_error=build_code_error(
                    code,
                    what_failed=(
                        f"The code failed for the trade of {queued.trade.symbol} at "
                        f"{queued.trade.timestamp}"
                    ),
                    message=result.message, line=result.line, stack=result.stack,
                ) if saves_last_code_error else None,
                counts_towards_pause=True,
            )
        rows.append(result.cells)
    if len(rows) != len(trades):
        raise RuntimeError(f"The user code sandbox gave {len(rows)} rows for {len(trades)} trades")
    return rows


def _limited_turn_wait_s(limit_s: float) -> float:
    """How long a run with *limit_s* in all waits for its owner's turn.

    All but what the run keeps for itself, and half of a short time.
    """
    return max(limit_s - _LIMITED_RUN_RESERVE_S, limit_s / 2)


def _describe_sandbox_error(exc: SandboxError) -> str:
    if isinstance(exc, SandboxUnreachableError):
        return "The user code sandbox is not running"
    if isinstance(exc, SandboxTooSlowError):
        return "The user code sandbox did not answer in time"
    return "The user code sandbox gave no usable answer"
