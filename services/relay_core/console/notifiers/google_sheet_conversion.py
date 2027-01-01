"""Conversion between the API payloads of a Google Sheet notifier and its record.

A payload becomes a record only with what Google and the sandbox said about
it (``google_sheet_checks.py``): ``CheckedSheetCreate`` and
``CheckedSheetPatch`` hold both.
"""

from dataclasses import dataclass

from relay_core.notifier.google_sheet.record import GoogleSheetRecord
from relay_core.notifier.google_sheet.settings import (
    GoogleSheetChoice,
    GoogleSheetSettings,
    NoSecrets,
)
from relay_core.notifier.google_sheet.sheet_access import CheckedSheet
from relay_core.owner_id import OwnerId

from ..api import ApiError
from ..models import (
    GoogleSheetNotifierCreate,
    GoogleSheetNotifierPatch,
    GoogleSheetNotifierView,
    NotifierCodeError,
    NotifierLimitWait,
    NotifierPauseByRelayPort,
    NotifierProblem,
)
from .enabled_change import change_enabled


@dataclass(frozen=True, slots=True)
class TradeQueueStatus:
    """What the trade queue knows about a notifier, for its owner."""

    last_problem: NotifierProblem | None
    # None when it cannot be read.
    waiting_trade_count: int | None
    # The limit that they wait for. None when there is none, and when it cannot be read.
    limit_wait: NotifierLimitWait | None = None
    # None when none is kept, and when it cannot be read.
    last_code_error: NotifierCodeError | None = None
    # When RelayPort pauses the notifier unless a trade is written, once its
    # owner had to be warned. None too when it cannot be read.
    pauses_at: str | None = None


UNKNOWN_QUEUE_STATUS = TradeQueueStatus(last_problem=None, waiting_trade_count=None)
NEW_NOTIFIER_QUEUE_STATUS = TradeQueueStatus(last_problem=None, waiting_trade_count=0)


@dataclass(frozen=True, slots=True)
class CheckedSheetCreate:
    payload: GoogleSheetNotifierCreate
    sheet: CheckedSheet


@dataclass(frozen=True, slots=True)
class CheckedSettings:
    """New settings, and the stored ones they were checked against.

    Only what differs between the two was checked, so the new ones may
    replace no others.
    """

    replaced: GoogleSheetSettings
    new: GoogleSheetSettings


@dataclass(frozen=True, slots=True)
class CheckedSheetPatch:
    patch: GoogleSheetNotifierPatch
    # None when the patch leaves the settings alone.
    settings: CheckedSettings | None


def to_settings(choice: GoogleSheetChoice, sheet: CheckedSheet) -> GoogleSheetSettings:
    return GoogleSheetSettings(
        connectionId=choice.connectionId,
        fileId=choice.fileId,
        sheetId=choice.sheetId,
        sandboxCode=choice.sandboxCode,
        keepUnsentDays=choice.keepUnsentDays,
        saveLastCodeError=choice.saveLastCodeError,
        fileName=sheet.file_name,
        sheetName=sheet.sheet_name,
    )


def google_sheet_record_from_create(
    checked: CheckedSheetCreate, *, notifier_id: str, owner_id: OwnerId, now: str,
) -> GoogleSheetRecord:
    payload = checked.payload
    return GoogleSheetRecord(
        id=notifier_id,
        owner_id=owner_id,
        name=payload.name,
        enabled=payload.enabled,
        relays=payload.relays,
        settings=to_settings(payload.settings, checked.sheet),
        secrets=NoSecrets(),
        created_at=now,
        updated_at=now,
        turned_on_at=now if payload.enabled else None,
        relayport_pause=None,
    )


def apply_google_sheet_patch(
    record: GoogleSheetRecord, checked: CheckedSheetPatch, *, now: str,
) -> GoogleSheetRecord:
    """Raises ``ApiError`` (409) when the settings changed since they were checked."""
    patch = checked.patch
    settings = record.settings
    if checked.settings is not None:
        if checked.settings.replaced != settings:
            raise ApiError(409, "This notifier was changed meanwhile. Reload it and try again")
        settings = checked.settings.new
    state = change_enabled(record, patch.enabled, now=now)
    return GoogleSheetRecord(
        id=record.id,
        owner_id=record.owner_id,
        name=patch.name if patch.name is not None else record.name,
        enabled=state.enabled,
        relays=patch.relays if "relays" in patch.model_fields_set else record.relays,
        settings=settings,
        secrets=record.secrets,
        created_at=record.created_at,
        updated_at=now,
        turned_on_at=state.turned_on_at,
        relayport_pause=state.relayport_pause,
    )


def to_google_sheet_view(
    record: GoogleSheetRecord, queue_status: TradeQueueStatus,
) -> GoogleSheetNotifierView:
    pause = record.relayport_pause
    return GoogleSheetNotifierView(
        id=record.id,
        type=record.type,
        name=record.name,
        enabled=record.enabled,
        relays=record.relays,
        settings=record.settings,
        turnedOnAt=record.turned_on_at,
        lastProblem=queue_status.last_problem,
        lastCodeError=queue_status.last_code_error,
        waitingTradeCount=queue_status.waiting_trade_count,
        limitWait=queue_status.limit_wait,
        pausedByRelayPort=None if pause is None else NotifierPauseByRelayPort(
            at=pause.paused_at, afterDays=pause.after_days,
        ),
        pausesAt=queue_status.pauses_at,
        createdAt=record.created_at,
        updatedAt=record.updated_at,
    )
