"""The trade queue of this process: its worker and its upkeep, started and stopped together."""

import logging
from dataclasses import dataclass

from .upkeep import TradeQueueUpkeep
from .wake import set_wake_worker
from .worker import TradeQueueWorker

log = logging.getLogger("deliveries.trade_queue")


@dataclass(frozen=True, slots=True)
class RunningTradeQueue:
    """The threads of the trade queue."""

    worker: TradeQueueWorker
    upkeep: TradeQueueUpkeep

    def stop(self, wait_s: float) -> bool:
        """Begin no new write, and wait up to *wait_s* for those going on.

        Returns True when every write ended in time. One that did not is
        handled like a crash by the next start: its part says that a send
        got no answer.
        """
        set_wake_worker(None)
        self.upkeep.stop(0)
        return self.worker.stop(wait_s)


_running: RunningTradeQueue | None = None


def start_trade_queue() -> RunningTradeQueue:
    """Start the worker and the upkeep, and have ``wake_trade_queue`` wake the worker.

    Raises:
        RuntimeError: When they already run.
    """
    global _running
    if _running is not None:
        raise RuntimeError("The trade queue already runs")
    worker = TradeQueueWorker()
    upkeep = TradeQueueUpkeep(worker.turn_log)
    worker.start()
    upkeep.start()
    set_wake_worker(worker.wake)
    _running = RunningTradeQueue(worker, upkeep)
    return _running


def _reset() -> None:
    """Stop the trade queue of this process (tests only)."""
    global _running
    if _running is not None:
        _running.stop(5.0)
    _running = None
