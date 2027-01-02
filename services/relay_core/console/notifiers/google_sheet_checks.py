"""What a save of a Google Sheet notifier checks before anything is stored.

The sandbox parses the code, and Google says whether rows can be added to the
sheet with the user's own account. Both can take seconds, so this runs before
the lock that guards changes. Only what changed is asked about: a new name, a
pause or other relays need neither. When one of the two does not answer,
nothing is stored.

What can change between the checks and the lock is looked at again inside it:
the stored settings (``apply_google_sheet_patch``) and the connected account
(``reject_disconnected_account``).
"""

import logging
import sqlite3
from collections.abc import Callable
from typing import ParamSpec, TypeVar

from relay_core.console_db.google_connections import OwnedGoogleConnections
from relay_core.notifier.google_sheet.record import GoogleSheetRecord, to_sheet_target
from relay_core.notifier.google_sheet.settings import GoogleSheetChoice
from relay_core.notifier.google_sheet.sheet_access import (
    CheckedSheet,
    SheetCheckError,
    SheetProblem,
    find_sheet_access,
)
from relay_core.owner_id import OwnerId

from ..api import ApiError, enforce_limit
from ..call_queue import CallQueueFullError
from ..google_calls import (
    FILE_CHECK_LIMIT_MESSAGE,
    QUEUE_FULL_MESSAGE,
    QUEUE_RETRY_AFTER_S,
)
from ..models import GoogleSheetNotifierCreate, GoogleSheetNotifierPatch
from ..sandbox_code.code_runs import reject_code_that_does_not_parse
from ..state import ConsoleState
from .google_sheet_conversion import (
    CheckedSettings,
    CheckedSheetCreate,
    CheckedSheetPatch,
    to_settings,
)

log = logging.getLogger("console.notifiers.google_sheet")

# Saves, test rows and requested tries together, per owner.
MAX_SHEET_CHANGES_PER_MINUTE = 20
# Requested tries of one notifier's waiting trades. Each can run its owner's
# code at once, and a try that is asked for repairs nothing.
MAX_REQUESTED_TRIES_PER_MINUTE = 3

_ACCOUNT_NOT_CONNECTED = "This Google account is not connected. Connect it, or choose another one"

_STATUS_BY_PROBLEM: dict[SheetProblem, int] = {
    "file_refused": 400,
    "sheet_refused": 400,
    "not_connected": 400,
    "access_ended": 409,
    "not_set_up": 409,
    "client_refused": 502,
    "too_many_requests": 429,
    "unavailable": 502,
}

# The setting the user has to change, or to repair. Null when it is none of them.
_FIELD_BY_PROBLEM: dict[SheetProblem, str | None] = {
    "file_refused": "settings.fileId",
    "sheet_refused": "settings.sheetId",
    "not_connected": "settings.connectionId",
    "access_ended": "settings.connectionId",
    "not_set_up": None,
    "client_refused": None,
    "too_many_requests": None,
    "unavailable": None,
}

# A test row takes the names from nowhere: they are only displayed.
_NOT_CHECKED = CheckedSheet(file_name="", sheet_name="")

_Params = ParamSpec("_Params")
_ResultT = TypeVar("_ResultT")


def enforce_change_limit(state: ConsoleState, owner_id: OwnerId) -> None:
    """Count a save, a test row or a requested try of the waiting trades.

    Raises ``ApiError`` (429) when there were too many.
    """
    enforce_limit(
        state.google_sheet_change_limit, owner_id,
        "Too many saves, tests and tries — try again in a minute",
    )


def enforce_requested_try_limit(state: ConsoleState, owner_id: OwnerId, notifier_id: str) -> None:
    """Count a requested try of the trades that wait for one notifier.

    Raises ``ApiError`` (429) when there were too many.
    """
    enforce_limit(
        state.requested_try_limit, f"{owner_id}:{notifier_id}",
        "The waiting trades were tried several times already — try again in a minute",
    )


async def run_google_call(
    state: ConsoleState,
    owner_id: OwnerId,
    call: Callable[_Params, _ResultT],
    *args: _Params.args,
    **kwargs: _Params.kwargs,
) -> _ResultT:
    """Run a blocking *call* to Google in the threads for them.

    Raises:
        ApiError: 429, when there is no place. Nothing ran.
    """
    try:
        running = state.google_calls.start(owner_id, call, *args, **kwargs)
    except CallQueueFullError:
        log.warning("Request refused: too many calls to Google in progress")
        raise ApiError(
            429, QUEUE_FULL_MESSAGE, headers={"Retry-After": str(QUEUE_RETRY_AFTER_S)},
        ) from None
    return await running


def _account_not_connected() -> ApiError:
    return ApiError(
        400, "Invalid request", fields={"settings.connectionId": _ACCOUNT_NOT_CONNECTED},
    )


async def _check_code(state: ConsoleState, owner_id: OwnerId, choice: GoogleSheetChoice) -> None:
    await reject_code_that_does_not_parse(
        state.code_checks, owner_id, choice.sandboxCode, field="settings.sandboxCode",
    )


async def _check_sheet(
    state: ConsoleState, owner_id: OwnerId, choice: GoogleSheetChoice,
) -> CheckedSheet:
    access = find_sheet_access()
    if access is None:
        raise ApiError(409, "Google is not set up on this RelayPort")
    enforce_limit(state.google_file_check_limit, owner_id, FILE_CHECK_LIMIT_MESSAGE)
    try:
        return await run_google_call(
            state, owner_id, access.check_target, owner_id, to_sheet_target(choice),
        )
    except SheetCheckError as exc:
        if exc.problem == "not_connected":
            raise _account_not_connected() from None
        field = _FIELD_BY_PROBLEM[exc.problem]
        raise ApiError(
            _STATUS_BY_PROBLEM[exc.problem], exc.user_message,
            fields=None if field is None else {field: exc.user_message},
        ) from None


async def check_sheet_create(
    state: ConsoleState, owner_id: OwnerId, payload: GoogleSheetNotifierCreate,
) -> CheckedSheetCreate:
    """Check everything a new notifier needs.

    Raises:
        ApiError: When something is refused, or could not be checked.
    """
    enforce_change_limit(state, owner_id)
    await _check_code(state, owner_id, payload.settings)
    return CheckedSheetCreate(payload, await _check_sheet(state, owner_id, payload.settings))


async def check_sheet_patch(
    state: ConsoleState, stored: GoogleSheetRecord, patch: GoogleSheetNotifierPatch,
) -> CheckedSheetPatch:
    """Check what *patch* changes. Raises as ``check_sheet_create``."""
    owner_id = stored.owner_id
    enforce_change_limit(state, owner_id)
    choice = patch.settings
    if choice is None:
        return CheckedSheetPatch(patch, settings=None)
    replaced = stored.settings
    sheet = CheckedSheet(file_name=replaced.fileName, sheet_name=replaced.sheetName)
    if choice.sandboxCode != replaced.sandboxCode:
        await _check_code(state, owner_id, choice)
    if to_sheet_target(choice) != to_sheet_target(replaced):
        sheet = await _check_sheet(state, owner_id, choice)
    return CheckedSheetPatch(
        patch, settings=CheckedSettings(replaced=replaced, new=to_settings(choice, sheet)),
    )


def sheet_create_for_test(payload: GoogleSheetNotifierCreate) -> CheckedSheetCreate:
    """*payload* for a test row, which tells itself what is wrong. Never store it."""
    return CheckedSheetCreate(payload, _NOT_CHECKED)


def sheet_patch_for_test(
    stored: GoogleSheetRecord, patch: GoogleSheetNotifierPatch,
) -> CheckedSheetPatch:
    """*patch* for a test row, as ``sheet_create_for_test``."""
    return CheckedSheetPatch(patch, settings=None if patch.settings is None else CheckedSettings(
        replaced=stored.settings, new=to_settings(patch.settings, _NOT_CHECKED),
    ))


def reject_disconnected_account(
    conn: sqlite3.Connection, record: GoogleSheetRecord, replaced: GoogleSheetRecord | None,
) -> None:
    """Refuse a newly chosen account that its owner has disconnected meanwhile.

    In the transaction that stores *record*. One that stays the same may be
    gone: the notifier can still be renamed or paused.

    Raises:
        ApiError: 400, with an error on the account.
    """
    if replaced is not None and to_sheet_target(replaced.settings) == to_sheet_target(
        record.settings,
    ):
        return
    connections = OwnedGoogleConnections(conn, record.owner_id)
    if connections.find_account_hash(record.settings.connectionId) is None:
        raise _account_not_connected()
