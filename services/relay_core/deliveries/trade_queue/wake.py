"""Waking the trade queue's worker, for the code that must not import it.

``notify()`` wakes the worker after it queued trades, and the notifier
routes after a save. The worker registers itself here when it starts.
Without a worker (web console off, tests) waking does nothing.
"""

import threading
from collections.abc import Callable

_lock = threading.Lock()
_wake_worker: Callable[[], None] | None = None


def set_wake_worker(wake_worker: Callable[[], None] | None) -> None:
    """Register what ``wake_trade_queue`` calls. None to register nothing."""
    global _wake_worker
    with _lock:
        _wake_worker = wake_worker


def wake_trade_queue() -> None:
    """Have the worker look for due trades now. Returns at once and never raises."""
    with _lock:
        wake_worker = _wake_worker
    if wake_worker is not None:
        wake_worker()
