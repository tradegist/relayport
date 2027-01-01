"""Writing rows to the Google Sheets of the users, for the Google Sheet notifier.

Implements ``SheetAccess`` of ``relay_core.notifier.google_sheet``. What the
requests of an append cost, and in which order they are made:

    take_write_place — nothing: it only looks at the limits (``request_limits``).
    prepare_append — the access token (from memory, or one request), then the
                     check of the file (one request): Google accepts rows for
                     a file in the bin, so only that check refuses one. Then
                     the check of the sheet (one request), which also tells its
                     current name: the write needs it, and a user can rename a
                     sheet. Last, the turn of the file.
    send           — one request, which adds every row or none. When Google
                     refuses the rows, one more tells whether the sheet is gone
                     or protected since.

A token that Google refuses is replaced and tried once more in the first
step. In the second, the token is dropped and the error says that the whole
part can be tried again at once: the caller commits "about to send" before
each write, so the write is not repeated here.

An error holds Google's status and a reason from a known list, never what
Google wrote.
"""

import logging
import sqlite3
from collections.abc import Sequence

from relay_core.notifier.google_sheet.sheet_access import (
    CheckedSheet,
    SheetCheckError,
    SheetTarget,
)
from relay_core.notifier.queued_notifier import (
    PartMustWaitError,
    QueuedSendError,
    WritePlace,
)
from relay_core.owner_id import OwnerId
from relay_core.user_code_sandbox.reply import Cell
from relay_core.versioned_db import SchemaVersionError

from .connections import GoogleConnections, SheetToWrite
from .errors import (
    AccessTokenRefusedError,
    ConnectionEndedError,
    ConnectionNotFoundError,
    FileRefusedError,
    GoogleClientRefusedError,
    GoogleError,
    GoogleNoAnswerError,
    GoogleNotConfiguredError,
    GoogleNotReachedError,
    GoogleTooManyRequestsError,
    RowsRefusedError,
    SheetRefusedError,
)
from .file_turns import FileTurnNotTakenError, FileTurns
from .request_limit_alerts import tell_host_google_refused_requests
from .request_limits import RequestLimitError
from .sheets import APPEND_DEADLINE_S, append_rows, check_sheet
from .time_limit import TimeLimit
from .user_messages import (
    ACCESS_ENDED,
    ACCOUNT_DISCONNECTED,
    CLIENT_REFUSED,
    GOOGLE_NOT_SET_UP,
    GOOGLE_UNAVAILABLE,
    ROWS_REFUSED,
    TOO_MANY_REQUESTS,
    WRITE_NOT_ANSWERED,
)

log = logging.getLogger("google.sheet_access")

# How long a thread waits for the turn of a file, then how long its part does.
_FILE_TURN_WAIT_S = 2.0
_FILE_TURN_RETRY_S = 5.0
# For the request that tells why Google refused the rows.
_SHEET_CHECK_DEADLINE_S = 10.0

_SHEET_CANNOT_BE_USED = "The sheet cannot be used"


def _to_reason(error: GoogleError) -> str:
    return f"Google: {error}"


def _to_wait(error: GoogleTooManyRequestsError) -> PartMustWaitError:
    return PartMustWaitError(error.wait_s, reached_limit="writes_per_minute")


def _describe_unreadable_account(error: Exception) -> QueuedSendError:
    return QueuedSendError(
        "The connected account cannot be read",
        reason=f"The console db cannot be read ({type(error).__name__})",
        outcome="not_sent", cause="server",
    )


def _describe_unsent(error: GoogleError) -> QueuedSendError:
    """What a failure before the write means for the trades."""
    if isinstance(error, GoogleNotConfiguredError):
        return QueuedSendError(
            "No Google client is set", reason="Google is not set up",
            outcome="not_sent", cause="server", owner_detail=GOOGLE_NOT_SET_UP,
        )
    if isinstance(error, GoogleClientRefusedError):
        return QueuedSendError(
            "Google refuses the client", reason=_to_reason(error),
            outcome="not_sent", cause="server", owner_detail=CLIENT_REFUSED,
            # ``GoogleConnections`` emailed the host.
            is_reported=True,
        )
    if isinstance(error, ConnectionEndedError):
        return QueuedSendError(
            "Google ended the access", reason="Google access ended",
            outcome="not_sent", cause="destination", owner_detail=ACCESS_ENDED,
            # ``GoogleConnections`` emailed the owner when the access ended.
            is_reported=True,
            counts_towards_pause=True,
        )
    # Google being down is not for the owner to fix.
    is_owners_to_fix = True
    if isinstance(error, ConnectionNotFoundError):
        reason, owner_detail = "Google account disconnected", ACCOUNT_DISCONNECTED
    elif isinstance(error, SheetRefusedError):
        reason, owner_detail = _SHEET_CANNOT_BE_USED, error.user_message
    elif isinstance(error, FileRefusedError):
        reason, owner_detail = "The Google Sheet cannot be used", error.user_message
    else:
        reason, owner_detail = _to_reason(error), GOOGLE_UNAVAILABLE
        is_owners_to_fix = False
    return QueuedSendError(
        "The rows were not sent", reason=reason,
        outcome="not_sent", cause="destination", owner_detail=owner_detail,
        counts_towards_pause=is_owners_to_fix,
    )


def to_checked_sheet(checked: SheetToWrite) -> CheckedSheet:
    return CheckedSheet(file_name=checked.spreadsheet.name, sheet_name=checked.sheet.title)


class _GoogleSheetAppend:
    """Rows that are ready, with the turn of their file. Implements ``SheetAppend``."""

    def __init__(
        self,
        connections: GoogleConnections,
        turns: FileTurns,
        owner_id: OwnerId,
        target: SheetTarget,
        rows: Sequence[Sequence[Cell]],
        checked: SheetToWrite,
    ) -> None:
        self._connections = connections
        self._turns = turns
        self._owner_id = owner_id
        self._target = target
        self._rows = rows
        self._sheet = checked.sheet
        self._access_token = checked.access_token
        self._has_written = False
        self._has_google_refused_requests = False
        self.names = to_checked_sheet(checked)

    def send(self, *, limit_s: float | None) -> None:
        limit = TimeLimit(limit_s)
        target = self._target
        try:
            deadline_s = limit.request_deadline_s(APPEND_DEADLINE_S)
        except GoogleError as error:
            raise _describe_unsent(error) from None
        self._has_written = True
        try:
            append_rows(
                self._access_token, target.file_id, self._sheet, self._rows,
                deadline_s=deadline_s,
            )
        except GoogleTooManyRequestsError as error:
            log.warning("A write was refused: %s", error)
            self._has_google_refused_requests = True
            raise _to_wait(error) from None
        except GoogleError as error:
            raise self._describe_failed_write(error, limit) from None

    def release(self) -> None:
        self._turns.give_back(self._target.file_id, has_written=self._has_written)
        if self._has_google_refused_requests:
            # Here, for the write and for the look at why its rows were refused:
            # between a write and the record of it, nothing may take time.
            tell_host_google_refused_requests()

    def _describe_failed_write(self, error: GoogleError, limit: TimeLimit) -> QueuedSendError:
        if isinstance(error, GoogleNotReachedError):
            return _describe_unsent(error)
        if isinstance(error, GoogleNoAnswerError):
            return QueuedSendError(
                "No answer to the write", reason=_to_reason(error),
                outcome="no_answer", cause="destination", owner_detail=WRITE_NOT_ANSWERED,
                counts_towards_pause=True,
            )
        if isinstance(error, AccessTokenRefusedError):
            self._connections.drop_access_token(
                self._owner_id, self._target.connection_id, self._access_token,
            )
            return QueuedSendError(
                "Google refused the access token", reason=_to_reason(error),
                outcome="refused", cause="destination", owner_detail=GOOGLE_UNAVAILABLE,
                can_retry_now=True,
            )
        if isinstance(error, GoogleClientRefusedError):
            return QueuedSendError(
                "Google refuses the client", reason=_to_reason(error),
                outcome="refused", cause="server", owner_detail=CLIENT_REFUSED,
            )
        is_owners_to_fix = True
        if isinstance(error, RowsRefusedError):
            reason, owner_detail = self._find_why_rows_are_refused(error, limit)
        elif isinstance(error, FileRefusedError):
            reason, owner_detail = "The Google Sheet cannot be used", error.user_message
        else:
            reason, owner_detail = _to_reason(error), GOOGLE_UNAVAILABLE
            is_owners_to_fix = False
        return QueuedSendError(
            "Google refused the rows", reason=reason,
            outcome="refused", cause="destination", owner_detail=owner_detail,
            counts_towards_pause=is_owners_to_fix,
        )

    def _find_why_rows_are_refused(
        self, error: RowsRefusedError, limit: TimeLimit,
    ) -> tuple[str, str]:
        """Google answers a sheet that is gone and one that is protected alike."""
        try:
            self._connections.count_other_read(self._owner_id, self._target.connection_id)
            check_sheet(
                self._access_token, self._target.file_id, self._target.sheet_id,
                deadline_s=limit.request_deadline_s(_SHEET_CHECK_DEADLINE_S),
            )
        except FileRefusedError as refused:
            return _SHEET_CANNOT_BE_USED, refused.user_message
        except GoogleError as unknown:
            log.info("Why Google refused the rows is not known (%s)", unknown)
            if (
                isinstance(unknown, GoogleTooManyRequestsError)
                # A limit of RelayPort's own asked Google nothing.
                and not isinstance(unknown, RequestLimitError)
            ):
                self._has_google_refused_requests = True
        except (sqlite3.Error, OSError, SchemaVersionError) as unreadable:
            # The console db could not be read to count the request. Caught
            # here: any error but a ``QueuedSendError`` that leaves ``send`` is
            # taken for a write without an answer. The type only: the message
            # can hold a file path.
            log.error(
                "Google connection %s: why Google refused the rows could not be looked "
                "up (%s)",
                self._target.connection_id, type(unreadable).__name__,
            )
        return _to_reason(error), ROWS_REFUSED


class GoogleSheetAccess:
    """Implements ``SheetAccess``. One per process: it holds the turns of the files."""

    def __init__(self, connections: GoogleConnections, turns: FileTurns | None = None) -> None:
        self._connections = connections
        self._turns = turns or FileTurns()

    def is_set_up(self) -> bool:
        return self._connections.has_client()

    def check_target(self, owner_id: OwnerId, target: SheetTarget) -> CheckedSheet:
        try:
            checked = self._connections.check_sheet_to_write(
                owner_id, target.connection_id, target.file_id, target.sheet_id,
            )
        except GoogleNotConfiguredError:
            raise SheetCheckError("not_set_up", GOOGLE_NOT_SET_UP) from None
        except GoogleClientRefusedError:
            raise SheetCheckError("client_refused", CLIENT_REFUSED) from None
        except ConnectionNotFoundError:
            raise SheetCheckError("not_connected", ACCOUNT_DISCONNECTED) from None
        except ConnectionEndedError:
            raise SheetCheckError("access_ended", ACCESS_ENDED) from None
        except SheetRefusedError as refused:
            raise SheetCheckError("sheet_refused", refused.user_message) from None
        except FileRefusedError as refused:
            raise SheetCheckError("file_refused", refused.user_message) from None
        except GoogleTooManyRequestsError as error:
            # ``GoogleConnections`` emailed the host when Google itself said so.
            log.warning("A Google Sheet could not be checked: %s", error)
            raise SheetCheckError("too_many_requests", TOO_MANY_REQUESTS) from None
        except GoogleError as error:
            log.warning("A Google Sheet could not be checked: %s", error)
            raise SheetCheckError("unavailable", GOOGLE_UNAVAILABLE) from None
        return to_checked_sheet(checked)

    def take_write_place(self, owner_id: OwnerId, target: SheetTarget) -> WritePlace:
        try:
            return self._connections.take_write_place(owner_id, target.connection_id)
        except RequestLimitError as error:
            raise _to_wait(error) from None
        except (sqlite3.Error, OSError, SchemaVersionError) as error:
            raise _describe_unreadable_account(error) from None

    def prepare_append(
        self,
        owner_id: OwnerId,
        target: SheetTarget,
        rows: Sequence[Sequence[Cell]],
        *,
        place: WritePlace,
        limit_s: float | None,
    ) -> _GoogleSheetAppend:
        limit = TimeLimit(limit_s)
        try:
            checked = self._connections.check_sheet_to_write(
                owner_id, target.connection_id, target.file_id, target.sheet_id,
                place=place, limit=limit,
            )
            left_s = limit.left_s()
        except GoogleTooManyRequestsError as error:
            # ``GoogleConnections`` emailed the host when Google itself said so.
            log.warning("A sheet could not be checked before a write: %s", error)
            raise _to_wait(error) from None
        except GoogleError as error:
            raise _describe_unsent(error) from None
        except (sqlite3.Error, OSError, SchemaVersionError) as error:
            raise _describe_unreadable_account(error) from None
        try:
            self._turns.take(target.file_id, wait_limit_s=(
                _FILE_TURN_WAIT_S if left_s is None else min(_FILE_TURN_WAIT_S, left_s)
            ))
        except FileTurnNotTakenError:
            raise PartMustWaitError(_FILE_TURN_RETRY_S) from None
        return _GoogleSheetAppend(
            self._connections, self._turns, owner_id, target, rows, checked,
        )
