"""Conversion between the console API's notifier payloads and stored records.

    create payload         →  NotifierRecord
    patch + NotifierRecord →  NotifierRecord
    NotifierRecord         →  NotifierView     (API response, no secrets)

The records themselves, and what the engines do with them, are in
``relay_core.notifier.records``.
"""

from relay_core.notifier.records import NotifierRecord, WebhookRecord
from relay_core.notifier.webhook_settings import WebhookSecrets, without_orphan_header_value
from relay_core.owner_id import OwnerId

from ..models import (
    NotifierCreate,
    NotifierPatch,
    NotifierView,
    SecretStatus,
    WebhookNotifierView,
    WebhookSecretsView,
)

# A hint shows the last characters of a stored secret so the operator can
# tell which one is set. Only for secrets long enough that four characters
# do not meaningfully help guess the rest.
_HINT_MIN_SECRET_LENGTH = 16

_HINT_LENGTH = 4


def record_from_create(
    payload: NotifierCreate, *, notifier_id: str, owner_id: OwnerId, now: str,
) -> NotifierRecord:
    """Build the record of a new notifier, owned by *owner_id*."""
    return WebhookRecord(
        id=notifier_id,
        owner_id=owner_id,
        name=payload.name,
        enabled=payload.enabled,
        relays=payload.relays,
        settings=payload.settings,
        secrets=without_orphan_header_value(payload.settings, payload.secrets),
        created_at=now,
        updated_at=now,
    )


def apply_patch(
    record: NotifierRecord, patch: NotifierPatch, *, now: str,
) -> NotifierRecord:
    """Return *record* with *patch* applied. Omitted fields are kept.

    Secrets: omitted = keep, a value = replace, explicit null = clear
    (``model_fields_set`` tells omitted from null).
    """
    settings = patch.settings if patch.settings is not None else record.settings

    secrets = record.secrets
    if patch.secrets is not None:
        header_value = (
            patch.secrets.headerValue
            if "headerValue" in patch.secrets.model_fields_set
            else secrets.headerValue
        )
        secrets = WebhookSecrets(
            secret=patch.secrets.secret or secrets.secret,
            headerValue=header_value,
        )

    return WebhookRecord(
        id=record.id,
        owner_id=record.owner_id,
        name=patch.name if patch.name is not None else record.name,
        enabled=patch.enabled if patch.enabled is not None else record.enabled,
        relays=patch.relays if "relays" in patch.model_fields_set else record.relays,
        settings=settings,
        secrets=without_orphan_header_value(settings, secrets),
        created_at=record.created_at,
        updated_at=now,
    )


def _secret_status(value: str | None) -> SecretStatus:
    if not value:
        return SecretStatus(isSet=False, hint=None)
    hint = value[-_HINT_LENGTH:] if len(value) >= _HINT_MIN_SECRET_LENGTH else None
    return SecretStatus(isSet=True, hint=hint)


def to_view(record: NotifierRecord) -> NotifierView:
    """Build the API representation. Secrets become ``SecretStatus`` only."""
    return WebhookNotifierView(
        id=record.id,
        type="webhook",
        name=record.name,
        enabled=record.enabled,
        relays=record.relays,
        settings=record.settings,
        secrets=WebhookSecretsView(
            secret=_secret_status(record.secrets.secret),
            headerValue=_secret_status(record.secrets.headerValue),
        ),
        createdAt=record.created_at,
        updatedAt=record.updated_at,
    )
