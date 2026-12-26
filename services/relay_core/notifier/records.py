"""Stored notifiers, typed — what the console db holds, as the engines use it.

The console db persists opaque JSON; the engines hold ``BaseNotifier``
instances. This module converts between the two:

    stored row  ⇄  NotifierRecord  →  BaseNotifier   (what the engines call)

Used only with the web console on: with the flag off, notifiers are built
from env by each backend's ``from_env()``.

Adding a notifier backend means: its stored settings next to
``webhook_settings.py``, a record class here (joined into the
``NotifierRecord`` union), and a branch for it in each function below that
builds or reads a record.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import ValidationError

from relay_core.console_db.notifiers import NotifierRow, StoreCorruptError
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

from .base import BaseNotifier
from .webhook import WebhookConfig, WebhookNotifier
from .webhook_settings import WebhookSecrets, WebhookSettings

_WEBHOOK_TYPE = "webhook"


@dataclass(frozen=True, slots=True)
class WebhookRecord:
    """A stored webhook notifier, fully typed, secrets included."""

    id: str
    # Whose notifier it is. It applies only to relays of the same owner.
    owner_id: OwnerId
    name: str
    enabled: bool
    # None = every relay of the same owner.
    relays: list[RelayId] | None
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
            owner_id=row.owner_id,
            name=row.name,
            enabled=row.enabled,
            # Relay ids, as stored. They are not checked against the relays
            # that run today: a relay taken out of RELAYS for a while stays
            # in the scope of its notifiers.
            relays=None if row.relays is None else [RelayId(r) for r in row.relays],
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
        owner_id=record.owner_id,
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
        owner_id=record.owner_id,
    )
