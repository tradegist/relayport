"""A notifier whose trades wait in the trade queue until they are written.

Its destination is slow, or adds a row each time it is sent a trade, so the
thread that polls or listens does not send to it. ``notify()`` commits its
trades to the deliveries db (``relay_core.deliveries.trade_queue``), which
counts as handled, and the queue's worker writes them in parts.

A part is written in two steps, so that the worker can commit that it is
about to send right before the only step with an effect outside the relay:

    prepare_part — builds what will be sent. No effect outside: it can be
                   done again any number of times.
    write_part   — one request to the destination.
    release_part — gives back what the first step took, such as the turn of
                   a destination that takes one request at a time.

A notifier that keeps trades for 0 days never uses the queue, and neither
does one whose owner's queue is full: ``notify()`` then takes the same steps
in its own thread, within a time limit (``direct_send.py``).

This module names no destination. ``notify()`` and the worker test for the
class.
"""

from abc import abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel

from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import RelayName, Trade

from .base import BaseNotifier, NotifierSendError

MAX_KEEP_UNSENT_DAYS = 30
DEFAULT_KEEP_UNSENT_DAYS = 7

# The whole of a direct send, the user's code included.
DIRECT_SEND_LIMIT_S = 15.0
# A direct send begins no write with less time left than this: one that is cut
# off may have been written.
MIN_DIRECT_WRITE_S = 5.0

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
#   deployment  — something the host runs (the user code sandbox, the
#                 settings of an API): the host is told, not the owner.
FailureCause = Literal["trade", "code", "destination", "deployment"]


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

    ``can_retry_now``: the same part can succeed if it is prepared and
    written again at once. ``is_reported``: whoever can fix it was already
    emailed by the notifier, so nobody else has to.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        outcome: PartOutcome,
        cause: FailureCause,
        owner_detail: str = "",
        can_retry_now: bool = False,
        is_reported: bool = False,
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
        self.is_reported = is_reported


class PartMustWaitError(Exception):
    """A part cannot be written before a time, and that is not a failure.

    For a turn that did not come, or a limit on writes: the part stays in
    the queue, nothing is counted against the notifier and nobody is told.
    Raised by ``prepare_part`` only, so before anything is sent.
    """

    def __init__(self, wait_s: float) -> None:
        super().__init__(f"The part must wait {wait_s:g} s")
        self.wait_s = wait_s


PreparedPartT = TypeVar("PreparedPartT")


class QueuedNotifier(BaseNotifier, Generic[PreparedPartT]):
    """Interface of the notifiers that use the trade queue."""

    def __init__(
        self,
        *,
        keep_unsent_days: int = DEFAULT_KEEP_UNSENT_DAYS,
        instance_label: str = "",
        display_name: str = "",
        owner_id: OwnerId | None = None,
    ) -> None:
        """
        Args:
            keep_unsent_days: How long a trade that could not be written yet
                is kept and tried again, 0 to 30. With 0 the queue is not
                used.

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

    @abstractmethod
    def prepare_part(
        self, trades: Sequence[QueuedTrade], *, limit_s: float | None = None,
    ) -> PreparedPartT:
        """Build what ``write_part`` sends for *trades*. No effect outside the relay.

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
