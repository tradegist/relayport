"""Typed notifier records — the bridge between the store, the API and the engines.

The store persists opaque JSON; the API speaks Pydantic models; the engines
hold ``BaseNotifier`` instances. This module converts between the three:

    store row  ⇄  NotifierRecord  →  NotifierView      (API response, no secrets)
                                  →  BaseNotifier      (what the engines call)

Adding a notifier backend means: a record class here (joined into the
``NotifierRecord`` union), its models in ``console/models.py``, and a branch
for it in each function below that builds or reads a record.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import TypeAdapter, ValidationError

from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.webhook import (
    WebhookConfig,
    WebhookNotifier,
)
from shared import RelayName

from ..models import (
    NotifierCreate,
    NotifierPatch,
    NotifierView,
    SecretStatus,
    WebhookNotifierView,
    WebhookSecrets,
    WebhookSecretsView,
    WebhookSettings,
)
from .store import NotifierRow, StoreCorruptError

_WEBHOOK_TYPE = "webhook"

# A hint shows the last characters of a stored secret so the operator can
# tell which one is set. Only for secrets long enough that four characters
# do not meaningfully help guess the rest.
_HINT_MIN_SECRET_LENGTH = 16

_HINT_LENGTH = 4

_RELAYS_ADAPTER: TypeAdapter[list[RelayName] | None] = TypeAdapter(list[RelayName] | None)


@dataclass(frozen=True, slots=True)
class WebhookRecord:
    """A stored webhook notifier, fully typed, secrets included."""

    id: str
    name: str
    enabled: bool
    # None = every relay.
    relays: list[RelayName] | None
    settings: WebhookSettings
    secrets: WebhookSecrets
    created_at: str
    updated_at: str


# Union alias — grows as notifier backends are added.
NotifierRecord = WebhookRecord


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_notifier_id() -> str:
    return uuid.uuid4().hex


def record_from_row(row: NotifierRow) -> NotifierRecord:
    """Give a stored row its types.

    Raises:
        StoreCorruptError: When the row cannot be read back. The message
            never includes stored values, and the Pydantic error is not
            chained — its text echoes the input, which holds secrets.
    """
    if row.type != _WEBHOOK_TYPE:
        raise StoreCorruptError(f"Notifier {row.id}: unknown type {row.type!r}")
    try:
        return WebhookRecord(
            id=row.id,
            name=row.name,
            enabled=row.enabled,
            relays=_RELAYS_ADAPTER.validate_python(row.relays),
            settings=WebhookSettings.model_validate_json(row.settings_json),
            secrets=WebhookSecrets.model_validate_json(row.secrets_json),
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
    except ValidationError as exc:
        raise StoreCorruptError(
            f"Notifier {row.id}: stored configuration is invalid "
            f"({exc.error_count()} validation error(s))"
        ) from None


def row_from_record(record: NotifierRecord) -> NotifierRow:
    return NotifierRow(
        id=record.id,
        type=_WEBHOOK_TYPE,
        name=record.name,
        enabled=record.enabled,
        relays=None if record.relays is None else list(record.relays),
        settings_json=record.settings.model_dump_json(),
        secrets_json=record.secrets.model_dump_json(),
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def load_records(rows: list[NotifierRow]) -> list[NotifierRecord]:
    return [record_from_row(row) for row in rows]


def _without_orphan_header_value(
    settings: WebhookSettings, secrets: WebhookSecrets,
) -> WebhookSecrets:
    """Drop the header value when there is no header to send it with."""
    if settings.headerName is None and secrets.headerValue is not None:
        return WebhookSecrets(secret=secrets.secret, headerValue=None)
    return secrets


def record_from_create(
    payload: NotifierCreate, *, notifier_id: str, now: str,
) -> NotifierRecord:
    return WebhookRecord(
        id=notifier_id,
        name=payload.name,
        enabled=payload.enabled,
        relays=payload.relays,
        settings=payload.settings,
        secrets=_without_orphan_header_value(payload.settings, payload.secrets),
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
        name=patch.name if patch.name is not None else record.name,
        enabled=patch.enabled if patch.enabled is not None else record.enabled,
        relays=patch.relays if "relays" in patch.model_fields_set else record.relays,
        settings=settings,
        secrets=_without_orphan_header_value(settings, secrets),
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


def build_notifier(record: NotifierRecord) -> BaseNotifier:
    return WebhookNotifier(
        WebhookConfig(
            url=record.settings.url,
            secret=record.secrets.secret,
            header_name=record.settings.headerName or "",
            header_value=record.secrets.headerValue or "",
        ),
        instance_label=record.id,
        display_name=record.name,
    )
