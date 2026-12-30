"""What is checked before a change of a notifier is stored, by its type.

``CheckedCreate`` and ``CheckedPatch`` are what ``conversion.py`` takes: a
type whose settings need a check has a class of its own there, so that a
payload cannot be stored without it. Those of a webhook need none.
"""

import sqlite3

from relay_core.notifier.google_sheet.record import GoogleSheetRecord
from relay_core.notifier.records import NotifierRecord
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.owner_id import OwnerId

from ..api import ApiError
from ..models import (
    GoogleSheetNotifierCreate,
    GoogleSheetNotifierPatch,
    NotifierCreate,
    NotifierPatch,
    WebhookNotifierCreate,
    WebhookNotifierPatch,
)
from ..state import ConsoleState
from .google_sheet_checks import (
    check_sheet_create,
    check_sheet_patch,
    reject_disconnected_account,
    sheet_create_for_test,
    sheet_patch_for_test,
)
from .google_sheet_conversion import CheckedSheetCreate, CheckedSheetPatch

CheckedCreate = WebhookNotifierCreate | CheckedSheetCreate
CheckedPatch = WebhookNotifierPatch | CheckedSheetPatch


def type_cannot_change() -> ApiError:
    return ApiError(
        400, "Invalid request", fields={"type": "The type of a notifier cannot change"},
    )


async def check_create(
    state: ConsoleState, owner_id: OwnerId, payload: NotifierCreate,
) -> CheckedCreate:
    """Raises ``ApiError`` when *payload* may not be stored."""
    match payload:
        case WebhookNotifierCreate():
            return payload
        case GoogleSheetNotifierCreate():
            return await check_sheet_create(state, owner_id, payload)


async def check_patch(
    state: ConsoleState, stored: NotifierRecord, patch: NotifierPatch,
) -> CheckedPatch:
    """Raises ``ApiError`` when *patch* may not be applied to *stored*."""
    match patch:
        case WebhookNotifierPatch():
            return patch
        case GoogleSheetNotifierPatch():
            if not isinstance(stored, GoogleSheetRecord):
                raise type_cannot_change()
            return await check_sheet_patch(state, stored, patch)


def create_for_test(payload: NotifierCreate) -> CheckedCreate:
    """*payload* for a test delivery only: nothing was checked."""
    match payload:
        case WebhookNotifierCreate():
            return payload
        case GoogleSheetNotifierCreate():
            return sheet_create_for_test(payload)


def patch_for_test(stored: NotifierRecord, patch: NotifierPatch) -> CheckedPatch:
    """*patch* for a test delivery only: nothing was checked."""
    match patch:
        case WebhookNotifierPatch():
            return patch
        case GoogleSheetNotifierPatch():
            if not isinstance(stored, GoogleSheetRecord):
                raise type_cannot_change()
            return sheet_patch_for_test(stored, patch)


def check_again_in_transaction(
    conn: sqlite3.Connection, record: NotifierRecord, replaced: NotifierRecord | None,
) -> None:
    """Look again at what can have changed since the checks.

    *replaced* is the stored notifier that *record* takes the place of. Raises
    ``ApiError`` when *record* may no longer be stored.
    """
    match record:
        case WebhookRecord():
            return
        case GoogleSheetRecord():
            reject_disconnected_account(
                conn, record, replaced if isinstance(replaced, GoogleSheetRecord) else None,
            )
