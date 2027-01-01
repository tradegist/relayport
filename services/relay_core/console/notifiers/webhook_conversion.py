"""Conversion between the API payloads of a webhook notifier and its record."""

from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.notifier.webhook.settings import WebhookSecrets, without_orphan_header_value
from relay_core.owner_id import OwnerId

from ..models import (
    WebhookNotifierCreate,
    WebhookNotifierPatch,
    WebhookNotifierView,
    WebhookSecretsView,
)
from .enabled_change import change_enabled
from .secret_status import to_secret_status


def webhook_record_from_create(
    payload: WebhookNotifierCreate, *, notifier_id: str, owner_id: OwnerId, now: str,
) -> WebhookRecord:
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
        turned_on_at=now if payload.enabled else None,
        relayport_pause=None,
    )


def apply_webhook_patch(
    record: WebhookRecord, patch: WebhookNotifierPatch, *, now: str,
) -> WebhookRecord:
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

    state = change_enabled(record, patch.enabled, now=now)
    return WebhookRecord(
        id=record.id,
        owner_id=record.owner_id,
        name=patch.name if patch.name is not None else record.name,
        enabled=state.enabled,
        relays=patch.relays if "relays" in patch.model_fields_set else record.relays,
        settings=settings,
        secrets=without_orphan_header_value(settings, secrets),
        created_at=record.created_at,
        updated_at=now,
        turned_on_at=state.turned_on_at,
        relayport_pause=state.relayport_pause,
    )


def to_webhook_view(record: WebhookRecord) -> WebhookNotifierView:
    return WebhookNotifierView(
        id=record.id,
        type=record.type,
        name=record.name,
        enabled=record.enabled,
        relays=record.relays,
        settings=record.settings,
        secrets=WebhookSecretsView(
            secret=to_secret_status(record.secrets.secret),
            headerValue=to_secret_status(record.secrets.headerValue),
        ),
        createdAt=record.created_at,
        updatedAt=record.updated_at,
    )
