"""Whose code runs next in the user code sandbox, for a delivery.

The container runs one user's code at a time. Every run for a delivery,
from the queue's worker or from a direct send, first takes a turn here, so
that the wait for the others is spent in the relay and not against the
run's own deadline, and so that one owner with many runs cannot go before
everybody else: of the owners that wait, the one served longest ago is next.
"""

import contextlib
import threading
import time
from collections.abc import Callable, Iterator

from relay_core.owner_id import OwnerId


class CodeTurnNotTakenError(Exception):
    """No turn came within the time the caller could wait."""


class CodeTurns:
    """One turn at a time, given to the waiting owner that was served longest ago."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._changed = threading.Condition()
        self._is_taken = False
        # Each waiting call, in the order it arrived.
        self._waiting: list[tuple[OwnerId, object]] = []
        # A counter, not a time: two turns never compare equal.
        self._turn_count = 0
        self._last_turn_of: dict[OwnerId, int] = {}

    def _find_next(self) -> object | None:
        """Return the ticket of the call that is next. Holding the lock."""
        next_ticket: object | None = None
        next_last_turn: int | None = None
        for owner_id, ticket in self._waiting:
            last_turn = self._last_turn_of.get(owner_id, 0)
            if next_last_turn is None or last_turn < next_last_turn:
                next_ticket, next_last_turn = ticket, last_turn
        return next_ticket

    @contextlib.contextmanager
    def take_turn(self, owner_id: OwnerId, *, wait_limit_s: float) -> Iterator[float]:
        """Hold the turn for the length of the block. Yields the seconds it waited.

        Raises:
            CodeTurnNotTakenError: When no turn came within *wait_limit_s*.
        """
        ticket = object()
        started_at = self._clock()
        with self._changed:
            self._waiting.append((owner_id, ticket))
            try:
                has_turn = self._changed.wait_for(
                    lambda: not self._is_taken and self._find_next() is ticket,
                    timeout=wait_limit_s,
                )
            finally:
                self._waiting.remove((owner_id, ticket))
            if not has_turn:
                # Another call may be next now.
                self._changed.notify_all()
                raise CodeTurnNotTakenError(
                    f"No turn in the user code sandbox within {wait_limit_s:g} s"
                )
            self._is_taken = True
            self._turn_count += 1
            self._last_turn_of[owner_id] = self._turn_count
        try:
            yield self._clock() - started_at
        finally:
            with self._changed:
                self._is_taken = False
                self._changed.notify_all()


# The turns of every run for a delivery in this process.
DELIVERY_CODE_TURNS = CodeTurns()
