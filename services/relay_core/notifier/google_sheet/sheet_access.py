"""What the core needs from Google to write to a sheet.

``integrations.google`` implements ``SheetAccess``, and ``main`` registers it
before the relays load. The core imports no integration, so this is where
the two meet.

A notifier looks it up when it writes, never when it is built: notifiers are
built at every start, and one that cannot write must not stop the relay.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from relay_core.notifier.queued_notifier import WritePlace
from relay_core.owner_id import OwnerId
from relay_core.user_code_sandbox.reply import Cell


@dataclass(frozen=True, slots=True)
class SheetTarget:
    """The sheet that rows are added to, and the Google account that adds them."""

    connection_id: str
    file_id: str = field(repr=False)
    sheet_id: int


@dataclass(frozen=True, slots=True)
class CheckedSheet:
    """What Google calls a target that rows can be added to."""

    file_name: str = field(repr=False)
    sheet_name: str = field(repr=False)


# Why a target cannot be used.
#   file_refused   — the user must choose another file, or change this one.
#   sheet_refused    — the same, of the sheet.
#   not_connected  — the user has no such Google account connected.
#   access_ended   — the user must reconnect the account.
#   not_set_up     — this deployment has no Google client.
#   client_refused — Google refuses this deployment's client.
#   too_many_requests — a limit on requests is reached, for a minute at most.
#   unavailable    — temporary.
SheetProblem = Literal[
    "file_refused", "sheet_refused", "not_connected", "access_ended", "not_set_up",
    "client_refused", "too_many_requests", "unavailable",
]


class SheetCheckError(Exception):
    """A target cannot be used. ``user_message`` says why, for the user."""

    def __init__(self, problem: SheetProblem, user_message: str) -> None:
        super().__init__(problem)
        self.problem: SheetProblem = problem
        self.user_message = user_message


class SheetAppend(Protocol):
    """Rows that are ready to be added, with the turn of their file."""

    @property
    def names(self) -> CheckedSheet:
        """What Google called the file and the sheet when they were checked for these rows."""
        ...

    def send(self, *, limit_s: float | None) -> None:
        """Add the rows, with one request. Once.

        Raises:
            QueuedSendError: They were not added, or may not have been.
        """
        ...

    def release(self) -> None:
        """Give the turn of the file back. Never raises."""
        ...


class SheetAccess(Protocol):
    """Writes to the Google Sheets of every user.

    Everything here but ``is_set_up`` blocks.
    """

    def is_set_up(self) -> bool:
        """Whether this deployment has a Google client, so that a user can connect."""
        ...

    def check_target(self, owner_id: OwnerId, target: SheetTarget) -> CheckedSheet:
        """Check that *owner_id* can add rows to *target*.

        Raises:
            SheetCheckError: Otherwise.
        """
        ...

    def take_write_place(self, owner_id: OwnerId, target: SheetTarget) -> WritePlace:
        """Take the right to make one write. Sends nothing and never waits.

        Raises:
            PartMustWaitError: A limit on writes is reached.
            QueuedSendError: The limits could not be looked at.
        """
        ...

    def prepare_append(
        self,
        owner_id: OwnerId,
        target: SheetTarget,
        rows: Sequence[Sequence[Cell]],
        *,
        place: WritePlace,
        limit_s: float | None,
    ) -> SheetAppend:
        """Do everything that can fail or wait before *rows* are added.

        Whoever gets the result must call its ``release``.

        Raises:
            PartMustWaitError: The turn of the file did not come, or too many
                requests were sent.
            QueuedSendError: With the outcome ``not_sent``.
        """
        ...


_registered: SheetAccess | None = None


def register_sheet_access(access: SheetAccess | None) -> None:
    """Set what every Google Sheet notifier of this process writes through."""
    global _registered
    _registered = access


def find_sheet_access() -> SheetAccess | None:
    return _registered
