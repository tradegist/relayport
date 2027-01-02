"""Whose preview runs next.

The container runs one piece of code at a time, and takes the previews that
wait for it in the order they arrive. So the previews wait here for their turn,
and one at a time is sent: the owner served longest ago is next. A user who
previews slow code again and again then takes one turn in each round, and not
every place in front of the others.

A preview waits on the event loop, where a wait holds no thread.
"""

import asyncio

from relay_core.owner_id import OwnerId


class OwnerHasAPreviewError(Exception):
    """The owner already has a preview that waits or runs."""


class TooManyPreviewsWaitError(Exception):
    """As many owners wait for their turn as may wait."""


class PreviewTurnNotTakenError(Exception):
    """The turn did not come in time."""


class PreviewTurns:
    """One preview at a time, the owner served longest ago first.

    Used from the event-loop thread only. ``take_turn`` checks the room left
    and joins those who wait with no ``await`` in between.
    """

    def __init__(self, *, max_waiting: int) -> None:
        self._max_waiting = max_waiting
        self._owner_with_the_turn: OwnerId | None = None
        self._waiting: dict[OwnerId, asyncio.Future[None]] = {}
        # A counter, not a time: two turns never compare equal.
        self._turn_count = 0
        self._last_turn_of: dict[OwnerId, int] = {}

    @property
    def waiting_count(self) -> int:
        """How many owners wait for their turn."""
        return sum(not turn.done() for turn in self._waiting.values())

    def refuse_without_a_place(self, owner_id: OwnerId) -> None:
        """Raise when a preview of *owner_id* could neither run nor wait.

        Raises:
            OwnerHasAPreviewError: When a preview of theirs is the reason.
            TooManyPreviewsWaitError: When too many owners wait.
        """
        if owner_id == self._owner_with_the_turn or owner_id in self._waiting:
            raise OwnerHasAPreviewError
        if len(self._waiting) >= self._max_waiting:
            raise TooManyPreviewsWaitError

    async def take_turn(self, owner_id: OwnerId, *, wait_limit_s: float) -> None:
        """Wait for the turn of *owner_id* and take it.

        Whoever took it calls ``give_back`` once, when the preview has really
        ended: a request that was cancelled leaves its run going on.

        Raises:
            OwnerHasAPreviewError, TooManyPreviewsWaitError: There is no place
                to wait. See ``refuse_without_a_place``.
            PreviewTurnNotTakenError: The turn did not come within
                *wait_limit_s*.
        """
        self.refuse_without_a_place(owner_id)
        if self._owner_with_the_turn is None:
            self._give_turn_to(owner_id)
            return
        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiting[owner_id] = turn
        try:
            # Not ``asyncio.wait_for``: on Python 3.11 it drops a cancellation that
            # comes after the turn was given, and the request would go on.
            async with asyncio.timeout(wait_limit_s):
                await turn
        except BaseException as exc:
            if self._waiting.get(owner_id) is turn:
                del self._waiting[owner_id]
            elif turn.done() and not turn.cancelled():
                # The turn came as the wait ended: nobody is there to use it.
                self.give_back(owner_id)
            if isinstance(exc, TimeoutError):
                raise PreviewTurnNotTakenError from None
            raise

    def give_back(self, owner_id: OwnerId) -> None:
        """End the turn of *owner_id* and give it to whoever is next."""
        if self._owner_with_the_turn != owner_id:
            return
        self._owner_with_the_turn = None
        # One whose wait has just ended is still listed until its task runs.
        still_waiting = [
            waiting_id for waiting_id, turn in self._waiting.items() if not turn.done()
        ]
        if not still_waiting:
            return
        # Of two that were served equally long ago, the one that waits longest.
        next_id = min(still_waiting, key=lambda waiting_id: self._last_turn_of.get(waiting_id, 0))
        turn = self._waiting.pop(next_id)
        self._give_turn_to(next_id)
        turn.set_result(None)

    def _give_turn_to(self, owner_id: OwnerId) -> None:
        self._owner_with_the_turn = owner_id
        self._turn_count += 1
        self._last_turn_of[owner_id] = self._turn_count
