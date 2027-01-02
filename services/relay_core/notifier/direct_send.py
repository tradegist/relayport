"""Writing a dispatch's trades with a queued notifier now, without the trade queue.

For a notifier that keeps unsent trades for 0 days, and for an owner whose
queue is full. It runs in the thread that polls or listens, so it has one
time limit for everything: the owner's turn, the user's code and the
destination. The wait for the owner's turn is short, and one for all the
direct sends of a dispatch: the dispatches that wait each hold such a thread.

The trades are written in the same parts of at most 25 as in the queue. Each
part is remembered as soon as it is written, so a send that stops halfway
goes on where it stopped when the engine sends the trades again.

"About to send" is committed before each write, for each trade. After three
sends in a row without an answer a trade is given up: the destination may
hold it three times already, and the engine would go on without end.
"""

import logging
import time
from collections.abc import Sequence
from typing import Literal

from relay_core.deliveries.trade_queue.limits import WriteLimit
from relay_core.deliveries.trade_queue.queueing import (
    OWNER_DIRECT_SENDS,
    DirectSendTurnNotTakenError,
    TradeQueueDispatch,
)
from relay_core.deliveries.trade_queue.store import split_trades
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import Trade

from .base import describe_notifier
from .debug_inbox import debug_webhook_url
from .models import WebhookPayloadTrades
from .queued_notifier import (
    DIRECT_SEND_LIMIT_S,
    MIN_DIRECT_WRITE_S,
    OUT_OF_TIME_REASON,
    PartMustWaitError,
    PartOutcome,
    QueuedNotifier,
    QueuedSendError,
    QueuedTrade,
    WritePlace,
)

log = logging.getLogger("notifier")

# What a direct send that did not fail leaves behind. ``delivered``: the
# notifier has every trade of the payload, from this send or an earlier one.
# ``already_handled``: rows say what became of the trades, and must not be
# written over: they wait in the queue, were written, or were given up.
DirectSendOutcome = Literal["delivered", "already_handled"]


def send_directly(
    notifier: QueuedNotifier[object],
    payload: WebhookPayloadTrades,
    trade_queue: TradeQueueDispatch,
    *,
    owner_id: OwnerId,
    turn_wait_ends_at: float,
) -> DirectSendOutcome | QueuedSendError:
    """Write the trades of *payload* with *notifier* now. Returns the outcome, or the error.

    One direct send per owner at a time. The trades the notifier was given
    before are left out, which is checked while holding the owner's turn: a
    second dispatch of the same trades waits, then finds them written.

    *turn_wait_ends_at* (``time.monotonic()``): until when the dispatch waits
    for the owner's turn. Its caller sets it once for all its direct sends, so
    after that time a turn is taken only if it is free.

    Raises:
        TradesNotQueuedError: The deliveries db could not say which trades to
            send, or could not count a send. What was not sent yet is not.
    """
    started_at = time.monotonic()
    ends_at = started_at + DIRECT_SEND_LIMIT_S
    turn_wait_limit_s = max(turn_wait_ends_at - started_at, 0.0)
    try:
        with OWNER_DIRECT_SENDS.take_turn(owner_id, wait_limit_s=turn_wait_limit_s):
            trades = trade_queue.find_trades_not_handled(notifier.instance_label)
            if trades is None:
                log.info(
                    "Notifier %s: this delivery is already handled (its trades wait in the "
                    "trade queue, or it was delivered or given up) — not sent again",
                    describe_notifier(notifier),
                )
                return "already_handled"
            if not trades:
                log.info(
                    "Notifier %s already has the trades of this delivery — not sent again",
                    describe_notifier(notifier),
                )
                return "delivered"
            with trade_queue.direct_send_under_way(notifier.instance_label) as try_round:
                return _DirectSend(
                    notifier, payload, trade_queue, ends_at=ends_at, try_round=try_round,
                ).send(trades)
    except DirectSendTurnNotTakenError as exc:
        return QueuedSendError(
            str(exc), reason="Other trades were still being written, so these were not.",
            outcome="not_sent", cause="trade",
        )


class _DirectSend:
    """One direct send, while its owner's turn is held."""

    def __init__(
        self,
        notifier: QueuedNotifier[object],
        payload: WebhookPayloadTrades,
        trade_queue: TradeQueueDispatch,
        *,
        ends_at: float,
        try_round: int,
    ) -> None:
        self._notifier = notifier
        self._payload = payload
        self._trade_queue = trade_queue
        self._ends_at = ends_at
        self._try_round = try_round
        self._given_up_count = 0

    def send(self, trades: Sequence[Trade]) -> DirectSendOutcome | QueuedSendError:
        to_send = self._trade_queue.give_up_unanswered_trades(
            self._notifier.instance_label, self._notifier_name, trades,
        )
        self._count_given_up(len(trades) - len(to_send))
        first_error: QueuedSendError | None = None
        for part in split_trades(to_send):
            error = self._write_part(part)
            if error is None:
                continue
            first_error = first_error or error
            if error.cause != "trade":
                # The next part would fail in the same way.
                break
        if first_error is not None:
            if first_error.code_error is not None:
                # After the last part: one that was written deletes the error.
                self._trade_queue.record_code_error(
                    self._notifier.instance_label, first_error.code_error,
                    try_round=self._try_round,
                )
            return first_error
        return "already_handled" if self._given_up_count else "delivered"

    @property
    def _notifier_name(self) -> str:
        return self._notifier.display_name or type(self._notifier).__name__

    def _left_s(self) -> float:
        return self._ends_at - time.monotonic()

    def _count_given_up(self, count: int) -> None:
        if not count:
            return
        self._given_up_count += count
        log.error(
            "Notifier %s: %d trade(s) were sent directly several times without an answer — "
            "given up; the destination may hold them",
            describe_notifier(self._notifier), count,
        )

    def _write_part(self, trades: Sequence[Trade]) -> QueuedSendError | None:
        """Write one part. None when it is settled: written, or given up."""
        error = self._try_part(trades)
        if error is not None and error.can_retry_now and error.outcome != "no_answer":
            error = self._try_part(trades)
        if error is not None:
            self._count_failure(error)
        return error

    def _count_failure(self, error: QueuedSendError) -> None:
        # A failure while the rows go to the debug inbox says nothing about
        # the notifier's own destination, and no write there would end it.
        if error.counts_towards_pause and not debug_webhook_url():
            self._trade_queue.record_counted_failure(
                self._notifier.instance_label, try_round=self._try_round,
            )

    def _try_part(self, trades: Sequence[Trade]) -> QueuedSendError | None:
        try:
            place = self._notifier.take_write_place()
        except PartMustWaitError as wait:
            return _to_send_error(wait)
        except QueuedSendError as error:
            return error
        try:
            if not self._notifier.counts_rows:
                return self._prepare_and_write(trades, place)
            if self._trade_queue.count_rows(len(trades)) is not None:
                return _limit_reached("rows_per_hour")
            failure = self._prepare_and_write(trades, place)
            # The rows go back only when a failure says that none was written.
            # An error that is raised leaves them counted: the part may be written.
            if failure is not None and failure.outcome != "no_answer":
                self._trade_queue.give_back_rows(len(trades))
            return failure
        finally:
            place.release()

    def _prepare_and_write(
        self, trades: Sequence[Trade], place: WritePlace,
    ) -> QueuedSendError | None:
        prepare_limit_s = self._left_s() - MIN_DIRECT_WRITE_S
        if prepare_limit_s <= 0:
            return _out_of_time()
        try:
            prepared = self._notifier.prepare_part(
                [
                    QueuedTrade(
                        trade=trade, broker=self._payload.broker,
                        relay_id=RelayId(self._payload.relayId),
                    )
                    for trade in trades
                ],
                place=place, limit_s=prepare_limit_s,
            )
        except PartMustWaitError as wait:
            return _to_send_error(wait)
        except QueuedSendError as error:
            return error
        except Exception as exc:
            return QueuedSendError(
                "prepare_part raised unexpectedly", reason=type(exc).__name__,
                outcome="not_sent", cause="trade",
            )
        try:
            return self._write_prepared_part(trades, prepared)
        finally:
            self._notifier.release_part(prepared)

    def _write_prepared_part(
        self, trades: Sequence[Trade], prepared: object,
    ) -> QueuedSendError | None:
        if self._left_s() < MIN_DIRECT_WRITE_S:
            return _out_of_time()
        notifier_id = self._notifier.instance_label
        self._trade_queue.begin_direct_send(notifier_id, trades)
        try:
            self._notifier.write_part(prepared, limit_s=max(self._left_s(), 1.0))
        except PartMustWaitError as wait:
            error = _to_send_error(wait, outcome="refused")
        except QueuedSendError as exc:
            error = exc
        except Exception as exc:
            # Nothing says that the request did not leave.
            error = QueuedSendError(
                "write_part raised unexpectedly", reason=type(exc).__name__,
                outcome="no_answer", cause="destination",
                counts_towards_pause=True,
            )
        else:
            self._trade_queue.record_trades_sent_directly(notifier_id, trades)
            if not debug_webhook_url():
                # The debug inbox says nothing about the notifier's own destination.
                self._trade_queue.record_direct_success(notifier_id)
            return None
        given_up_count = self._trade_queue.end_direct_send(
            notifier_id, self._notifier_name, trades, error.outcome,
        )
        self._count_given_up(given_up_count)
        if given_up_count == len(trades):
            self._count_failure(error)
            return None
        # Trades that were sent fewer times than the others are sent again.
        return error


def _limit_reached(
    limit: WriteLimit, *, outcome: PartOutcome = "not_sent",
) -> QueuedSendError:
    return QueuedSendError(
        "A limit on writes is reached",
        reason="Too many rows were sent, so the trades were not written.",
        # The next part would meet the same limit.
        outcome=outcome, cause="destination", reached_limit=limit,
    )


def _to_send_error(
    wait: PartMustWaitError, *, outcome: PartOutcome = "not_sent",
) -> QueuedSendError:
    """A direct send does not wait: what the queue would wait for ends it."""
    if wait.reached_limit is not None:
        return _limit_reached(wait.reached_limit, outcome=outcome)
    if wait.waits_for_code_turn:
        return QueuedSendError(
            "The part had to wait for its turn to run the code",
            reason="RelayPort was too busy to run the code in time, so the trades were not written.",
            # The next part would wait for the same turn.
            outcome=outcome, cause="destination",
        )
    return QueuedSendError(
        "The part had to wait",
        reason="The file was busy with other writes, so the trades were not written.",
        outcome=outcome, cause="destination",
    )


def _out_of_time() -> QueuedSendError:
    return QueuedSendError(
        "No time was left to write", reason=OUT_OF_TIME_REASON,
        outcome="not_sent", cause="destination",
    )
