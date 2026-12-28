"""Bounds the calls to Google that the console makes at once.

A call can last as long as Google takes to answer. It runs in threads of its
own, so that a slow Google never takes the ones the engines, the session
check and the rest of the console share.
"""

import asyncio
import functools
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import ParamSpec, TypeVar

from relay_core.owner_id import OwnerId

_Params = ParamSpec("_Params")
_ResultT = TypeVar("_ResultT")

MAX_CONCURRENT_CALLS = 4
MAX_WAITING_CALLS = 8
# Running and waiting together, so that one user cannot take every place.
MAX_CALLS_PER_OWNER = 3


class GoogleCallQueueFullError(Exception):
    """Too many calls to Google are already running or waiting."""


class GoogleCallQueue:
    """Used from the event-loop thread only.

    ``start`` checks the room left and takes a place with no ``await`` in
    between. The thread that ran the call gives the place back, so a request
    that is cancelled keeps it until its call has really ended.
    """

    def __init__(
        self,
        max_concurrent: int = MAX_CONCURRENT_CALLS,
        max_waiting: int = MAX_WAITING_CALLS,
        max_per_owner: int = MAX_CALLS_PER_OWNER,
    ) -> None:
        self._executor = ThreadPoolExecutor(max_concurrent, thread_name_prefix="google")
        self._max_accepted = max_concurrent + max_waiting
        self._max_per_owner = max_per_owner
        # Changed by the worker threads too, under the lock.
        self._accepted: Counter[OwnerId] = Counter()
        self._accepted_lock = threading.Lock()

    def refuse_if_full(self, owner_id: OwnerId) -> None:
        """Raise when a call of *owner_id* would find no place.

        Raises:
            GoogleCallQueueFullError
        """
        with self._accepted_lock:
            is_full = (
                self._accepted.total() >= self._max_accepted
                or self._accepted[owner_id] >= self._max_per_owner
            )
        if is_full:
            raise GoogleCallQueueFullError

    def start(
        self,
        owner_id: OwnerId,
        call: Callable[_Params, _ResultT],
        *args: _Params.args,
        **kwargs: _Params.kwargs,
    ) -> asyncio.Future[_ResultT]:
        """Run the blocking *call* in a worker thread.

        Raises:
            GoogleCallQueueFullError: When there is no place. Nothing ran.
        """
        self.refuse_if_full(owner_id)
        running = self._executor.submit(functools.partial(call, *args, **kwargs))
        with self._accepted_lock:
            self._accepted[owner_id] += 1
        # Before the wrapping: whoever waits for the result finds it given back.
        running.add_done_callback(lambda _: self._give_back(owner_id))
        return asyncio.wrap_future(running)

    def _give_back(self, owner_id: OwnerId) -> None:
        with self._accepted_lock:
            self._accepted[owner_id] -= 1
            if not self._accepted[owner_id]:
                del self._accepted[owner_id]

    def close(self) -> None:
        """Let the running calls end, and start none of the waiting ones."""
        self._executor.shutdown(wait=False, cancel_futures=True)
