"""A stored webhook notifier: read from its row, and made into a notifier."""

from dataclasses import dataclass
from typing import ClassVar, Literal

from relay_core.console_db.notifiers import NotifierRow

from ..base_record import BaseNotifierRecord, relay_ids_from_stored
from .notifier import WebhookConfig, WebhookNotifier
from .settings import WebhookSecrets, WebhookSettings


@dataclass(frozen=True, slots=True)
class WebhookRecord(BaseNotifierRecord):
    """A stored webhook notifier, fully typed, secrets included."""

    type: ClassVar[Literal["webhook"]] = "webhook"

    settings: WebhookSettings
    secrets: WebhookSecrets


def webhook_record_from_row(row: NotifierRow) -> WebhookRecord:
    """Give a stored row of type ``webhook`` its types.

    Raises:
        ValidationError: When the stored settings or secrets are invalid.
            Its text echoes them: ``records.record_from_row`` replaces it.
    """
    return WebhookRecord(
        id=row.id,
        owner_id=row.owner_id,
        name=row.name,
        enabled=row.enabled,
        relays=relay_ids_from_stored(row.relays),
        settings=WebhookSettings.model_validate_json(row.settings_json),
        secrets=WebhookSecrets.model_validate_json(row.secrets_json),
        created_at=row.created_at,
        updated_at=row.updated_at,
        turned_on_at=row.turned_on_at,
        relayport_pause=row.relayport_pause,
    )


def build_webhook_notifier(record: WebhookRecord) -> WebhookNotifier:
    return WebhookNotifier(
        WebhookConfig(
            url=record.settings.url,
            secret=record.secrets.secret,
            header_name=record.settings.headerName or "",
            header_value=record.secrets.headerValue or "",
        ),
        instance_label=record.id,
        display_name=record.name,
        owner_id=record.owner_id,
    )
