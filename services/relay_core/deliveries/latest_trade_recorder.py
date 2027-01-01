"""Keeps the latest trade of each relay and source, away from the deliveries.

``notify()`` hands over the trades it is about to send, and goes on at once.
One thread then selects, encrypts and writes them, on one connection that it
opens for its first trade and keeps. Keeping a trade is a convenience for its
owner: whatever goes wrong with it is logged, and a delivery never waits for
it nor fails because of it. After a failure the connection is closed, and the
next trade opens another.

Nothing is kept unless ``start_latest_trade_recorder`` ran, which ``main``
does with the web console on.

Nothing of a trade is logged: a failure names the relay and the type of the
error.
"""

import logging
import queue
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import Source, Trade
from shared.time_format import to_epoch

from .latest_trades import OwnedLatestTrades
from .store import init_db

log = logging.getLogger("deliveries.latest_trades")

# Each is a reference to the trades of one payload. The thread needs
# milliseconds for one, so more wait only when the deliveries db is stuck.
MAX_WAITING_PAYLOADS = 32

# What the trades of a payload are kept as. ``made_up``: from the
# development-only fake-fill route.
LatestTradeKind = Literal["real", "made_up"]


@dataclass(frozen=True, slots=True)
class _SentTrades:
    """The trades of one payload."""

    owner_id: OwnerId
    relay_id: RelayId
    kind: LatestTradeKind
    trades: Sequence[Trade] = field(repr=False)


def _to_executed_at(trade: Trade, now: int) -> int:
    """Return when *trade* was executed: 0 when it does not say.

    Never later than *now*: one wrong time in the future would otherwise
    keep every later trade out.
    """
    try:
        return min(to_epoch(trade.timestamp), now)
    except ValueError:
        return 0


def select_latest_per_source(
    trades: Iterable[Trade], now: int,
) -> dict[Source, tuple[int, Trade]]:
    """Return ``{source: (executed at, trade)}``. Of two at the same time, the last."""
    latest: dict[Source, tuple[int, Trade]] = {}
    for trade in trades:
        executed_at = _to_executed_at(trade, now)
        if trade.source not in latest or executed_at >= latest[trade.source][0]:
            latest[trade.source] = (executed_at, trade)
    return latest


class LatestTradeRecorder:
    """The queue and its thread."""

    def __init__(
        self,
        *,
        max_waiting: int = MAX_WAITING_PAYLOADS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        # None ends the thread.
        self._waiting: queue.Queue[_SentTrades | None] = queue.Queue(max_waiting)
        self._clock = clock
        # Opened, used and closed by the thread only.
        self._conn: sqlite3.Connection | None = None
        # Daemon: a trade that is not kept never holds up the end of the process.
        self._thread = threading.Thread(
            target=self._record_until_closed, name="latest-trades", daemon=True,
        )
        self._thread.start()

    def hand_over(
        self,
        trades: Sequence[Trade],
        *,
        owner_id: OwnerId,
        relay_id: RelayId,
        kind: LatestTradeKind,
    ) -> None:
        """Have the latest of *trades* kept. Returns at once and never raises."""
        if not trades:
            return
        try:
            self._waiting.put_nowait(_SentTrades(owner_id, relay_id, kind, trades))
        except Exception as exc:
            _log_not_kept(relay_id, exc)

    def _record_until_closed(self) -> None:
        try:
            while (sent := self._waiting.get()) is not None:
                try:
                    self._record(sent)
                except Exception as exc:
                    _log_not_kept(sent.relay_id, exc)
        finally:
            self._close_connection()

    def _record(self, sent: _SentTrades) -> None:
        latest = select_latest_per_source(sent.trades, int(self._clock()))
        for executed_at, trade in latest.values():
            try:
                OwnedLatestTrades(self._get_connection(), sent.owner_id).record_trade(
                    sent.relay_id, trade,
                    executed_at=executed_at, is_made_up=sent.kind == "made_up",
                )
            except Exception as exc:
                # The latest trade of another source can still be kept.
                _log_not_kept(sent.relay_id, exc)
                self._close_connection()

    def _get_connection(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = init_db()
        return self._conn

    def _close_connection(self) -> None:
        """Close the connection, which also rolls back what a failure left open."""
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            conn.close()
        except sqlite3.Error as exc:
            log.warning("The connection of the latest trades was not closed (%s)", type(exc).__name__)

    def close(self, timeout_s: float = 5.0) -> None:
        """Record what waits, and end the thread."""
        self._waiting.put(None, timeout=timeout_s)
        self._thread.join(timeout_s)


def _log_not_kept(relay_id: RelayId, exc: Exception) -> None:
    # The type only, and no traceback: a message can quote the trade.
    log.warning("[%s] The latest trade was not kept (%s)", relay_id, type(exc).__name__)


_recorder: LatestTradeRecorder | None = None


def start_latest_trade_recorder() -> LatestTradeRecorder:
    """Start the recorder ``hand_over_latest_trades`` uses. Once per process.

    Raises:
        RuntimeError: When it already runs.
    """
    global _recorder
    if _recorder is not None:
        raise RuntimeError("The recorder of the latest trades already runs")
    _recorder = LatestTradeRecorder()
    return _recorder


def hand_over_latest_trades(
    trades: Sequence[Trade], *, owner_id: OwnerId, relay_id: RelayId, kind: LatestTradeKind,
) -> None:
    """Have the latest of *trades* kept, if the recorder runs. Never raises, never waits."""
    if _recorder is not None:
        _recorder.hand_over(trades, owner_id=owner_id, relay_id=relay_id, kind=kind)


def _reset() -> None:
    """End the recorder after it recorded what waits (tests only)."""
    global _recorder
    if _recorder is not None:
        _recorder.close()
    _recorder = None
