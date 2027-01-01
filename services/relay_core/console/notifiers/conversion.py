"""Conversion between the console API's notifier payloads and stored records.

    checked create payload         →  NotifierRecord
    checked patch + NotifierRecord →  NotifierRecord
    NotifierRecord                 →  NotifierView     (API response, no secrets)

Each function picks the conversion of the notifier's type; those are in one
module per type (``webhook_conversion.py``, ``google_sheet_conversion.py``).
The checks before a change is stored are in ``checks.py``. The records
themselves, and what the engines do with them, are in
``relay_core.notifier.records``.
"""

from typing import overload

from relay_core.notifier.google_sheet.record import GoogleSheetRecord
from relay_core.notifier.records import NotifierRecord
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.owner_id import OwnerId

from ..models import (
    NotifierView,
    WebhookNotifierCreate,
    WebhookNotifierPatch,
    WebhookNotifierView,
)
from .checks import CheckedCreate, CheckedPatch, type_cannot_change
from .google_sheet_conversion import (
    CheckedSheetCreate,
    CheckedSheetPatch,
    apply_google_sheet_patch,
    google_sheet_record_from_create,
    to_google_sheet_view,
)
from .queue_status import UNKNOWN_QUEUE_STATUS, TradeQueueStatus
from .webhook_conversion import (
    apply_webhook_patch,
    to_webhook_view,
    webhook_record_from_create,
)


@overload
def record_from_create(
    payload: WebhookNotifierCreate, *, notifier_id: str, owner_id: OwnerId, now: str,
) -> WebhookRecord: ...


@overload
def record_from_create(
    payload: CheckedCreate, *, notifier_id: str, owner_id: OwnerId, now: str,
) -> NotifierRecord: ...


def record_from_create(
    payload: CheckedCreate, *, notifier_id: str, owner_id: OwnerId, now: str,
) -> NotifierRecord:
    """Build the record of a new notifier, owned by *owner_id*."""
    match payload:
        case WebhookNotifierCreate():
            return webhook_record_from_create(
                payload, notifier_id=notifier_id, owner_id=owner_id, now=now,
            )
        case CheckedSheetCreate():
            return google_sheet_record_from_create(
                payload, notifier_id=notifier_id, owner_id=owner_id, now=now,
            )


@overload
def apply_patch(record: WebhookRecord, patch: CheckedPatch, *, now: str) -> WebhookRecord: ...


@overload
def apply_patch(record: NotifierRecord, patch: CheckedPatch, *, now: str) -> NotifierRecord: ...


def apply_patch(record: NotifierRecord, patch: CheckedPatch, *, now: str) -> NotifierRecord:
    """Return *record* with *patch* applied. Omitted fields are kept.

    Secrets: omitted = keep, a value = replace, explicit null = clear
    (``model_fields_set`` tells omitted from null).

    Raises:
        ApiError: 400, when the patch is for another type of notifier. 409,
            when the settings it was checked against changed meanwhile.
    """
    # Every case returns or raises, so mypy reports a type without one.
    match record:
        case WebhookRecord():
            if not isinstance(patch, WebhookNotifierPatch):
                raise type_cannot_change()
            return apply_webhook_patch(record, patch, now=now)
        case GoogleSheetRecord():
            if not isinstance(patch, CheckedSheetPatch):
                raise type_cannot_change()
            return apply_google_sheet_patch(record, patch, now=now)


@overload
def to_view(record: WebhookRecord) -> WebhookNotifierView: ...


@overload
def to_view(
    record: NotifierRecord, queue_status: TradeQueueStatus = UNKNOWN_QUEUE_STATUS,
) -> NotifierView: ...


def to_view(
    record: NotifierRecord, queue_status: TradeQueueStatus = UNKNOWN_QUEUE_STATUS,
) -> NotifierView:
    """Build the API representation. Secrets become ``SecretStatus`` only.

    *queue_status* is shown for the types that use the trade queue.
    """
    match record:
        case WebhookRecord():
            return to_webhook_view(record)
        case GoogleSheetRecord():
            return to_google_sheet_view(record, queue_status)
