"""Stored notifiers, typed — what the console db holds, as the engines use it.

The console db persists opaque JSON; the engines hold ``BaseNotifier``
instances. This module converts between the two:

    stored row  ⇄  NotifierRecord  →  BaseNotifier   (what the engines call)

Used only with the web console on: with the flag off, notifiers are built
from env by each backend's ``from_env()``.

What is common to every type is here and in ``base_record.py``. What is
specific to one type is in its own package (``webhook/record.py``). Adding a
type means its name in ``base_record.NotifierType``, its package with a
record class, joined into the ``NotifierRecord`` union, and a branch for it
in ``record_from_row`` and ``build_notifier``: mypy fails where one is
missing.
"""

import uuid
from datetime import UTC, datetime

from pydantic import ValidationError

from relay_core.console_db.notifiers import NotifierRow, StoreCorruptError

from .base import BaseNotifier
from .base_record import find_notifier_type
from .google_sheet.record import (
    GoogleSheetRecord,
    build_google_sheet_notifier,
    google_sheet_record_from_row,
)
from .webhook.record import WebhookRecord, build_webhook_notifier, webhook_record_from_row

# Union alias — grows as notifier backends are added.
NotifierRecord = WebhookRecord | GoogleSheetRecord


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
    notifier_type = find_notifier_type(row.type)
    if notifier_type is None:
        raise StoreCorruptError(f"Notifier {row.id}: unknown type {row.type!r}")
    try:
        match notifier_type:
            case "webhook":
                return webhook_record_from_row(row)
            case "google_sheet":
                return google_sheet_record_from_row(row)
    except ValidationError as exc:
        raise StoreCorruptError(
            f"Notifier {row.id}: stored configuration is invalid "
            f"({exc.error_count()} validation error(s))"
        ) from None


def row_from_record(record: NotifierRecord) -> NotifierRow:
    return NotifierRow(
        id=record.id,
        owner_id=record.owner_id,
        type=record.type,
        name=record.name,
        enabled=record.enabled,
        relays=None if record.relays is None else list(record.relays),
        settings_json=record.settings.model_dump_json(),
        secrets_json=record.secrets.model_dump_json(),
        created_at=record.created_at,
        updated_at=record.updated_at,
        turned_on_at=record.turned_on_at,
        relayport_pause=record.relayport_pause,
    )


def load_records(rows: list[NotifierRow]) -> list[NotifierRecord]:
    return [record_from_row(row) for row in rows]


def build_notifier(record: NotifierRecord) -> BaseNotifier:
    match record:
        case WebhookRecord():
            return build_webhook_notifier(record)
        case GoogleSheetRecord():
            return build_google_sheet_notifier(record)
