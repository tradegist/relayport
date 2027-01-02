"""A notifier whose trades wait in the trade queue until they are written.

Its destination is slow, or adds a row each time it is sent a trade, so the
thread that polls or listens does not send to it. ``notify()`` commits its
trades to the deliveries db (``relay_core.deliveries.trade_queue``), which
counts as handled, and the queue's worker writes them in parts.

A part is written in steps, so that a limit is checked before anything is
run or asked, and so that the worker can commit that it is about to send right
before the only step with an effect outside the relay:

    take_write_place — the right to make one write, within the limits of the
                   destination. Never waits.
    prepare_part — builds what will be sent. No effect outside: it can be
                   done again any number of times.
    write_part   — one request to the destination.
    release_part — gives back what the first step took, such as the turn of
                   a destination that takes one request at a time.

The queue stores no trade of a notifier that keeps trades for 0 days, nor of
one whose owner's queue is full: ``notify()`` then takes the same steps in
its own thread, within a time limit (``direct_send.py``). Such a notifier is
a ``QueuedNotifier`` all the same, and its stored record has its
``trade_queue_settings``.

This module names no destination. ``notify()`` and the worker test for the
class.
"""

from abc import abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Generic, Literal, Protocol, TypeVar

from pydantic import BaseModel

from relay_core.deliveries.trade_queue.code_error import CodeErrorDetail
from relay_core.deliveries.trade_queue.limits import WriteLimit
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import RelayName, Trade

from .base import BaseNotifier, NotifierSendError

MAX_KEEP_UNSENT_DAYS = 30
DEFAULT_KEEP_UNSENT_DAYS = 7

# The whole of a direct send, the user's code included.
DIRECT_SEND_LIMIT_S = 15.0
# How long a dispatch waits for its owner's turn, for all its direct sends
# together. It waits in a thread that polls, listens or serves the console, and
# those are few: an owner with many dispatches at once must not hold them all.
DIRECT_SEND_TURN_WAIT_S = 2.0
# A direct send begins no write with less time left than this: one that is cut
# off may have been written.
MIN_DIRECT_WRITE_S = 5.0

# Shown to the owner when a direct send had no time left for its write.
OUT_OF_TIME_REASON = "Writing took too long and was stopped."

# What a dispatch is. ``replay``: sent again on purpose, so a queued notifier
# takes its trades once more. ``preliminary``: fills without their commission,
# which come again when they are final, so a queued notifier is not given them.
SendKind = Literal["regular", "replay", "preliminary"]

# What became of a part that was not written.
#   refused   — the destination answered, and did not take it.
#   not_sent  — nothing left the relay: the request was not built, or no
#               connection could be opened.
#   no_answer — the request was sent and no answer came. The destination may
#               have written the part.
PartOutcome = Literal["refused", "not_sent", "no_answer"]

# What a failure concerns, which decides what is held back.
#   trade       — these trades only.
#   code        — the user's code failed as a whole: every trade of the notifier.
#   destination — the destination or the access to it: every trade of the notifier.
#   server      — something the host runs (the user code sandbox, the
#                 settings of an API): the host is told, not the owner.
FailureCause = Literal["trade", "code", "destination", "server"]


@dataclass(frozen=True, slots=True)
class QueuedTrade:
    """One trade a queued notifier is given, with the relay it came from."""

    trade: Trade = field(repr=False)
    broker: RelayName
    relay_id: RelayId


class QueuedSendError(NotifierSendError):
    """A part was not written, or a direct send failed.

    ``reason`` is a few words that are safe anywhere. ``owner_detail`` is for
    the owner only: it can quote the user's code or a trade, so it is stored
    encrypted and never logged or emailed.

    ``code_error``: what the user's code failed with, for the owner only as
    well. None for any other failure, and for a notifier whose owner does not
    want it saved (``QueuedNotifier.saves_last_code_error``).

    ``can_retry_now``: the same part can succeed if it is prepared and
    written again at once. ``is_reported``: whoever can fix it was already
    emailed by the notifier, so nobody else has to. ``reached_limit``: a
    direct send or a test row was not sent because of a limit, which is not a
    failure of the notifier.

    ``counts_towards_pause``: only the owner can end it, so a notifier that
    keeps failing this way is paused after some days. Say it where the error is
    raised, and only for a failure that its owner can do something about: not
    for a destination that is down, a limit, or a problem on the server. A write
    without an answer counts too.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        outcome: PartOutcome,
        cause: FailureCause,
        owner_detail: str = "",
        code_error: CodeErrorDetail | None = None,
        can_retry_now: bool = False,
        is_reported: bool = False,
        reached_limit: WriteLimit | None = None,
        counts_towards_pause: bool = False,
    ) -> None:
        super().__init__(
            message,
            reason=reason,
            test_detail=owner_detail or reason,
            was_rejected=outcome == "refused",
            can_retry_now=can_retry_now,
            # On the queue's schedule, and a direct send by the engine.
            can_retry_later=True,
        )
        self.outcome: PartOutcome = outcome
        self.cause: FailureCause = cause
        self.owner_detail = owner_detail
        self.code_error = code_error
        self.is_reported = is_reported
        self.reached_limit: WriteLimit | None = reached_limit
        self.counts_towards_pause = counts_towards_pause


class PartMustWaitError(Exception):
    """A part cannot be written before a time, and that is not a failure.

    For a turn that did not come, or a limit on writes: the part stays in
    the queue, nothing is counted against the notifier and nobody is told.
    ``reached_limit`` is None for a turn. ``waits_for_code_turn``: the turn is
    the one of the user's code, which other users' code holds, and not one of
    the destination. Raised before anything is sent, or by ``write_part`` when
    the destination itself refuses because of a limit: it then took nothing.
    """

    def __init__(
        self,
        wait_s: float,
        *,
        reached_limit: WriteLimit | None = None,
        waits_for_code_turn: bool = False,
    ) -> None:
        super().__init__(f"The part must wait {wait_s:g} s")
        self.wait_s = wait_s
        self.reached_limit: WriteLimit | None = reached_limit
        self.waits_for_code_turn = waits_for_code_turn


class WritePlace(Protocol):
    """The right to make one write. Whoever takes it calls ``release``, once."""

    def mark_used(self) -> None:
        """Say that a request to the destination is about to be sent."""
        ...

    def release(self) -> None:
        """End the place. One that was not used does not count. Never raises."""
        ...


class UnlimitedWritePlace:
    """The place of a write that no limit of the destination concerns."""

    def mark_used(self) -> None:
        """Nothing counts it."""

    def release(self) -> None:
        """Nothing was taken."""


PreparedPartT = TypeVar("PreparedPartT")


class QueuedNotifier(BaseNotifier, Generic[PreparedPartT]):
    """Interface of the notifiers that use the trade queue."""

    def __init__(
        self,
        *,
        keep_unsent_days: int = DEFAULT_KEEP_UNSENT_DAYS,
        saves_last_code_error: bool = False,
        instance_label: str = "",
        display_name: str = "",
        owner_id: OwnerId | None = None,
    ) -> None:
        """
        Args:
            keep_unsent_days: How long a trade that could not be written yet
                is kept and tried again, 0 to 30. With 0 the queue is not
                used.
            saves_last_code_error: Whether the last error of its owner's code is
                kept for them. False for a type that runs no such code.

        Raises:
            ValueError: When *keep_unsent_days* is out of range.
        """
        super().__init__(
            instance_label=instance_label, display_name=display_name, owner_id=owner_id,
        )
        if not 0 <= keep_unsent_days <= MAX_KEEP_UNSENT_DAYS:
            raise ValueError(
                f"A queued notifier keeps unsent trades for 0 to {MAX_KEEP_UNSENT_DAYS} "
                f"days, not {keep_unsent_days}"
            )
        self.keep_unsent_days = keep_unsent_days
        self.saves_last_code_error = saves_last_code_error

    @property
    def counts_rows(self) -> bool:
        """Whether the rows it writes count towards its owner's rows per hour."""
        return True

    def take_write_place(self) -> WritePlace:
        """Take the right to make one write, before anything is prepared.

        Quick: it runs no code of the user's, asks the destination nothing
        and never waits for a place.

        Raises:
            PartMustWaitError: A limit is reached.
            QueuedSendError: The limits could not be looked at, with the
                outcome ``not_sent``.
        """
        return UnlimitedWritePlace()

    @abstractmethod
    def prepare_part(
        self, trades: Sequence[QueuedTrade], *, place: WritePlace, limit_s: float | None = None,
    ) -> PreparedPartT:
        """Build what ``write_part`` sends for *trades*. No effect outside the relay.

        *place* is held by the caller until the part is released.

        *limit_s* is all the time it may take, in a direct send. None for a
        part of the queue: the notifier's own limits apply.

        Raises:
            PartMustWaitError: The part may not be written yet.
            QueuedSendError: With the outcome ``not_sent``.
        """
        ...

    @abstractmethod
    def write_part(self, prepared: PreparedPartT, *, limit_s: float | None = None) -> None:
        """Write one part to the destination, with one request.

        Any other exception than the one below is taken as "sent, no
        answer": the caller cannot know that nothing was written.

        Raises:
            PartMustWaitError: The destination says that it got too many
                requests, and did not take the part.
            QueuedSendError: The part was not written, or may not have been.
        """
        ...

    def release_part(self, prepared: PreparedPartT) -> None:
        """Give back what ``prepare_part`` took.

        Called once for every part that was prepared, whether it was written
        or not. Must not raise.
        """

    @abstractmethod
    def write_test(self, text: str) -> None:
        """Write *text* to the destination, on request of the user.

        It holds no trade and does not run the user's code.

        Raises:
            QueuedSendError: When it was not written, or may not have been.
        """
        ...

    def send(self, payload: BaseModel) -> None:
        """Not for this kind of notifier: its trades are written in parts.

        Raises:
            RuntimeError: Always. ``notify()`` hands its trades to the queue
                or to ``direct_send``.
        """
        raise RuntimeError(
            f"A queued notifier is not sent a {type(payload).__name__}: its trades are "
            "written in parts"
        )
