"""What ``notify()`` does with the trade queue while it dispatches one payload.

``TradeQueueDispatch`` is the queue as one dispatch sees it: is the owner's
queue full, which trades a notifier was not given yet, and the commit that
stores them. Every read and write it cannot do raises
``TradesNotQueuedError``: unlike a delivery record, the queue decides
whether a trade is written twice, so "could not check" never means "go on".

This module must not import ``relay_core.notifier`` at runtime: the notifier
package imports it.
"""

import contextlib
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field

from relay_core.encryption.stored_value import StoredValueError
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import SchemaVersionError
from shared import RelayName, Trade

from ..store import DeliveryKey, connect
from .code_error import CodeErrorDetail
from .limits import MAX_WAITING_BYTES, MAX_WAITING_TRADES
from .store import OwnedTradeQueue, SendEnd, TradesToQueue

log = logging.getLogger("deliveries.trade_queue")


class TradesNotQueuedError(Exception):
    """The trade queue could not be read or written for a dispatch.

    Nothing was stored for any queued notifier. The caller must NOT mark the
    fills: the engine sends them again. The message names ids and the type
    of the failure only.
    """


class DirectSendTurnNotTakenError(Exception):
    """Another direct send of the same owner did not end in time."""


@dataclass(frozen=True, slots=True)
class NotifierToQueue:
    """A queued notifier that the trades of a dispatch are stored for."""

    notifier_id: str
    notifier_name: str
    keep_unsent_days: int


@dataclass(frozen=True, slots=True)
class DispatchedTrades:
    """The trades of one payload, and the relay that dispatches them."""

    owner_id: OwnerId
    relay_id: RelayId
    delivery_id: str
    broker: RelayName
    trades: Sequence[Trade] = field(repr=False)
    # Empty, or the id of the replay that sends these trades again.
    replay_id: str = ""


class TradeQueueDispatch:
    """The trade queue for one dispatch. Built by ``open_trade_queue_dispatch``.

    *conn* is None when the deliveries db could not be opened: every method
    then raises ``TradesNotQueuedError``.
    """

    def __init__(
        self,
        conn: sqlite3.Connection | None,
        dispatched: DispatchedTrades,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._queue = None if conn is None else OwnedTradeQueue(conn, dispatched.owner_id)
        self._dispatched = dispatched
        self._clock = clock
        self._rows_counted_at = 0

    def _key(self, notifier_id: str) -> DeliveryKey:
        return DeliveryKey(
            relay_id=self._dispatched.relay_id, delivery_id=self._dispatched.delivery_id,
            notifier_id=notifier_id, replay_id=self._dispatched.replay_id,
        )

    def _not_queued(self, action: str, exc: Exception | None) -> TradesNotQueuedError:
        cause = "the deliveries db is unavailable" if exc is None else type(exc).__name__
        return TradesNotQueuedError(
            f"Delivery {self._dispatched.delivery_id}: cannot {action} ({cause})"
        )

    def is_full(self) -> bool:
        """True when the owner's queue takes no more: new trades are sent directly.

        A payload is taken whole while the owner is below both limits, so
        either can be passed by one payload.
        """
        if self._queue is None:
            raise self._not_queued("read the trade queue", None)
        try:
            usage = self._queue.get_usage()
        except sqlite3.Error as exc:
            raise self._not_queued("read the trade queue", exc) from exc
        return usage.trade_count >= MAX_WAITING_TRADES or usage.stored_bytes >= MAX_WAITING_BYTES

    def find_trades_not_handled(self, notifier_id: str) -> list[Trade] | None:
        """Return the trades of this dispatch that the notifier was not given yet.

        None when the delivery is already handled for that notifier (its
        trades wait in the queue or were written, or the relay gave up on
        them): nothing is to be sent, and its row must be left as it is. All
        the trades for a replay.
        """
        if self._dispatched.replay_id:
            return list(self._dispatched.trades)
        if self._queue is None:
            raise self._not_queued("read the trade queue", None)
        try:
            return self._queue.find_trades_not_handled(
                self._key(notifier_id), self._dispatched.broker, self._dispatched.trades,
            )
        except sqlite3.Error as exc:
            raise self._not_queued("read the trade queue", exc) from exc

    def give_up_unanswered_trades(
        self, notifier_id: str, notifier_name: str, trades: Sequence[Trade],
    ) -> list[Trade]:
        """Record as lost those of *trades* that were sent too often without an answer.

        Returns the others. All of them for a replay: its sends are not
        counted, because its trades may be sent again any number of times.

        Raises:
            TradesNotQueuedError: The counts could not be read. Nothing may
                be sent.
        """
        if self._dispatched.replay_id:
            return list(trades)
        if self._queue is None:
            raise self._not_queued("write the trade queue", None)
        try:
            return self._queue.give_up_unanswered_trades(
                self._key(notifier_id), self._dispatched.broker, trades,
                notifier_name=notifier_name, now=int(self._clock()),
            )
        except sqlite3.Error as exc:
            raise self._not_queued("write the trade queue", exc) from exc

    @contextlib.contextmanager
    def direct_send_under_way(self, notifier_id: str) -> Iterator[int]:
        """Say that a direct send goes on for the length of the block.

        A notifier is not paused meanwhile. Yields its ``try_round``, for
        ``record_counted_failure``.

        Raises:
            TradesNotQueuedError: It could not be committed. Nothing may be sent.
        """
        if self._queue is None:
            raise self._not_queued("write the trade queue", None)
        try:
            try_round = self._queue.mark_sending_directly(notifier_id, now=int(self._clock()))
        except sqlite3.Error as exc:
            raise self._not_queued("write the trade queue", exc) from exc
        try:
            yield try_round
        finally:
            try:
                self._queue.clear_sending_directly(notifier_id)
            except sqlite3.Error as exc:
                log.error(
                    "Notifier %s: the end of a direct send could not be recorded (%s)",
                    notifier_id, type(exc).__name__,
                )

    def record_direct_success(self, notifier_id: str) -> None:
        """Record that a direct send, a replay included, wrote a part. Logs when it cannot."""
        if self._queue is None:
            return
        try:
            self._queue.record_direct_success(notifier_id, now=int(self._clock()))
        except sqlite3.Error as exc:
            log.error(
                "Notifier %s: a direct send succeeded, but that could not be recorded (%s)",
                notifier_id, type(exc).__name__,
            )

    def record_counted_failure(self, notifier_id: str, *, try_round: int) -> None:
        """Record that a direct send failed in a way that counts towards a pause.

        Logs when it cannot.
        """
        if self._queue is None:
            return
        try:
            self._queue.record_counted_failure(
                notifier_id, try_round=try_round, now=int(self._clock()),
            )
        except sqlite3.Error as exc:
            log.error(
                "Notifier %s: the failure of a direct send could not be recorded (%s)",
                notifier_id, type(exc).__name__,
            )

    def record_code_error(
        self, notifier_id: str, detail: CodeErrorDetail, *, try_round: int,
    ) -> None:
        """Keep the error that the user's code ended a direct send with. Logs when it cannot."""
        if self._queue is None:
            return
        try:
            self._queue.record_code_error(
                notifier_id, detail, try_round=try_round, now=int(self._clock()),
            )
        except (sqlite3.Error, StoredValueError) as exc:
            log.error(
                "Notifier %s: the error of its code could not be stored (%s)",
                notifier_id, type(exc).__name__,
            )

    def begin_direct_send(self, notifier_id: str, trades: Sequence[Trade]) -> None:
        """Commit that *trades* are about to be sent directly.

        Raises:
            TradesNotQueuedError: It could not be committed. Nothing may be
                sent: it would not be counted.
        """
        if self._dispatched.replay_id:
            return
        if self._queue is None:
            raise self._not_queued("write the trade queue", None)
        try:
            self._queue.begin_direct_send(
                self._key(notifier_id), self._dispatched.broker, trades, now=int(self._clock()),
            )
        except sqlite3.Error as exc:
            raise self._not_queued("write the trade queue", exc) from exc

    def end_direct_send(
        self, notifier_id: str, notifier_name: str, trades: Sequence[Trade], end: SendEnd,
    ) -> int:
        """Record how a direct send that did not write *trades* ended.

        Returns how many of them are given up. Logs when it cannot: the send
        then stays counted as one without an answer.
        """
        if self._dispatched.replay_id or self._queue is None:
            return 0
        try:
            return self._queue.end_direct_send(
                self._key(notifier_id), self._dispatched.broker, trades, end,
                notifier_name=notifier_name, now=int(self._clock()),
            )
        except sqlite3.Error as exc:
            log.error(
                "Delivery %s: how a direct send of notifier %s ended could not be recorded (%s)",
                self._dispatched.delivery_id, notifier_id, type(exc).__name__,
            )
            return 0

    def count_rows(self, row_count: int) -> int | None:
        """Count rows that are about to be written directly (``OwnedTradeQueue.count_rows``).

        Returns None when they were counted, else the seconds until there is room.

        Raises:
            TradesNotQueuedError: They could not be counted. Nothing may be sent.
        """
        if self._queue is None:
            raise self._not_queued("write the trade queue", None)
        now = int(self._clock())
        try:
            room_at = self._queue.count_rows(row_count, now=now)
        except sqlite3.Error as exc:
            raise self._not_queued("write the trade queue", exc) from exc
        if room_at is None:
            self._rows_counted_at = now
            return None
        return room_at - now

    def give_back_rows(self, row_count: int) -> None:
        """Undo the last ``count_rows``, whose rows were not written. Logs when it cannot."""
        if self._queue is None:
            return
        try:
            self._queue.give_back_rows(row_count, counted_at=self._rows_counted_at)
        except sqlite3.Error as exc:
            log.error(
                "Delivery %s: rows that were not written stay counted for an hour (%s)",
                self._dispatched.delivery_id, type(exc).__name__,
            )

    def record_trades_sent_directly(self, notifier_id: str, trades: Sequence[Trade]) -> None:
        """Record that a direct send wrote *trades*. Logs when it cannot.

        Not for a replay, whose trades may be sent again any number of times.
        """
        if self._dispatched.replay_id:
            return
        try:
            if self._queue is None:
                raise self._not_queued("write the trade queue", None)
            self._queue.record_trades_sent_directly(
                self._key(notifier_id), self._dispatched.broker, trades, now=int(self._clock()),
            )
        except (sqlite3.Error, TradesNotQueuedError) as exc:
            # The trades are written. If the fills are not marked, the
            # engine sends them again and they are written once more.
            log.error(
                "Delivery %s: written directly by notifier %s, but that could not "
                "be recorded (%s)",
                self._dispatched.delivery_id, notifier_id, type(exc).__name__,
            )

    def queue_trades(
        self, notifiers: Sequence[NotifierToQueue], *, has_debug_override: bool,
    ) -> dict[str, int]:
        """Commit the trades of this dispatch for each of *notifiers*.

        Returns ``{notifier id: trades stored}``: 0 for a notifier that was
        queued all of them before.

        Raises:
            TradesNotQueuedError: Nothing was stored for any of them.
        """
        if self._queue is None:
            raise self._not_queued("write the trade queue", None)
        now = int(self._clock())
        entries = [
            TradesToQueue(
                key=self._key(notifier.notifier_id),
                notifier_name=notifier.notifier_name,
                broker=self._dispatched.broker,
                trades=self._dispatched.trades,
                keep_until=now + notifier.keep_unsent_days * 86400,
                has_debug_override=has_debug_override,
            )
            for notifier in notifiers
        ]
        try:
            return self._queue.queue_trades(entries, now=now)
        except (sqlite3.Error, StoredValueError) as exc:
            raise self._not_queued("write the trade queue", exc) from exc


@contextlib.contextmanager
def open_trade_queue_dispatch(dispatched: DispatchedTrades) -> Iterator[TradeQueueDispatch]:
    """Open the trade queue for one dispatch, in the calling thread.

    It uses the connection of the delivery recorder when one is open for the
    same dispatch, and one of its own otherwise. Never raises on a deliveries
    db that cannot be opened: see ``TradeQueueDispatch``.
    """
    with contextlib.ExitStack() as opened:
        conn: sqlite3.Connection | None
        try:
            conn = opened.enter_context(connect())
        except (sqlite3.Error, OSError, SchemaVersionError) as exc:
            # The type only: the message can hold a file path.
            log.error(
                "Delivery %s: cannot open the deliveries db for the trade queue (%s)",
                dispatched.delivery_id, type(exc).__name__,
            )
            conn = None
        yield TradeQueueDispatch(conn, dispatched)


class OwnerDirectSends:
    """One direct send per owner at a time.

    A direct send runs in the thread that polls or listens, and can take 15
    seconds. An owner with many orders at once, a notifier that keeps
    nothing and slow code would otherwise run as many at once. The sends that
    wait for the turn hold such a thread too, so whoever asks for it gives a
    short *wait_limit_s* (``DIRECT_SEND_TURN_WAIT_S``).
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[OwnerId, threading.Lock] = {}

    @contextlib.contextmanager
    def take_turn(self, owner_id: OwnerId, *, wait_limit_s: float) -> Iterator[float]:
        """Hold the owner's turn for the length of the block. Yields the seconds it waited.

        Raises:
            DirectSendTurnNotTakenError: When the turn did not come within
                *wait_limit_s*.
        """
        with self._guard:
            lock = self._locks.setdefault(owner_id, threading.Lock())
        started_at = time.monotonic()
        # The acquisition is the check: no look at the lock before it.
        if not lock.acquire(timeout=wait_limit_s):
            raise DirectSendTurnNotTakenError(
                f"Another direct send of this owner did not end within {wait_limit_s:g} s"
            )
        try:
            yield time.monotonic() - started_at
        finally:
            lock.release()


# The direct sends of every dispatch in this process.
OWNER_DIRECT_SENDS = OwnerDirectSends()
