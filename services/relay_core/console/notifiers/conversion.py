"""Conversion between the console API's notifier payloads and stored records.

    create payload         →  NotifierRecord
    patch + NotifierRecord →  NotifierRecord
    NotifierRecord         →  NotifierView     (API response, no secrets)

Each function picks the conversion of the notifier's type; those are in one
module per type (``webhook_conversion.py``). The records themselves, and
what the engines do with them, are in ``relay_core.notifier.records``.
"""

from relay_core.notifier.records import NotifierRecord
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.owner_id import OwnerId

from ..api import ApiError
from ..models import (
    NotifierCreate,
    NotifierPatch,
    NotifierView,
    WebhookNotifierCreate,
    WebhookNotifierPatch,
)
from .webhook_conversion import (
    apply_webhook_patch,
    to_webhook_view,
    webhook_record_from_create,
)


def record_from_create(
    payload: NotifierCreate, *, notifier_id: str, owner_id: OwnerId, now: str,
) -> NotifierRecord:
    """Build the record of a new notifier, owned by *owner_id*."""
    match payload:
        case WebhookNotifierCreate():
            return webhook_record_from_create(
                payload, notifier_id=notifier_id, owner_id=owner_id, now=now,
            )


def apply_patch(
    record: NotifierRecord, patch: NotifierPatch, *, now: str,
) -> NotifierRecord:
    """Return *record* with *patch* applied. Omitted fields are kept.

    Secrets: omitted = keep, a value = replace, explicit null = clear
    (``model_fields_set`` tells omitted from null).

    Raises:
        ApiError: 400, when the patch is for another type of notifier.
    """
    match record, patch:
        case WebhookRecord(), WebhookNotifierPatch():
            return apply_webhook_patch(record, patch, now=now)
    raise ApiError(
        400, "Invalid request", fields={"type": "The type of a notifier cannot change"},
    )


def to_view(record: NotifierRecord) -> NotifierView:
    """Build the API representation. Secrets become ``SecretStatus`` only."""
    match record:
        case WebhookRecord():
            return to_webhook_view(record)
