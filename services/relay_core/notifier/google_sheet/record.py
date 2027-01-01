"""A stored Google Sheet notifier: read from its row, and made into a notifier."""

from dataclasses import dataclass
from typing import ClassVar, Literal

from relay_core.console_db.notifiers import NotifierRow

from ..base_record import BaseNotifierRecord, relay_ids_from_stored
from .notifier import GoogleSheetConfig, GoogleSheetNotifier
from .settings import GoogleSheetChoice, GoogleSheetSettings, NoSecrets
from .sheet_access import CheckedSheet, SheetTarget


@dataclass(frozen=True, slots=True)
class GoogleSheetRecord(BaseNotifierRecord):
    """A stored Google Sheet notifier, fully typed."""

    type: ClassVar[Literal["google_sheet"]] = "google_sheet"

    settings: GoogleSheetSettings
    secrets: NoSecrets


def google_sheet_record_from_row(row: NotifierRow) -> GoogleSheetRecord:
    """Give a stored row of type ``google_sheet`` its types.

    Raises:
        ValidationError: When the stored settings are invalid.
    """
    return GoogleSheetRecord(
        id=row.id,
        owner_id=row.owner_id,
        name=row.name,
        enabled=row.enabled,
        relays=relay_ids_from_stored(row.relays),
        settings=GoogleSheetSettings.model_validate_json(row.settings_json),
        secrets=NoSecrets.model_validate_json(row.secrets_json),
        created_at=row.created_at,
        updated_at=row.updated_at,
        turned_on_at=row.turned_on_at,
        relayport_pause=row.relayport_pause,
    )


def to_sheet_target(choice: GoogleSheetChoice) -> SheetTarget:
    return SheetTarget(
        connection_id=choice.connectionId, file_id=choice.fileId, sheet_id=choice.sheetId,
    )


def build_google_sheet_notifier(record: GoogleSheetRecord) -> GoogleSheetNotifier:
    return GoogleSheetNotifier(
        GoogleSheetConfig(
            target=to_sheet_target(record.settings),
            stored_names=CheckedSheet(
                file_name=record.settings.fileName, sheet_name=record.settings.sheetName,
            ),
            sandbox_code=record.settings.sandboxCode,
            keep_unsent_days=record.settings.keepUnsentDays,
            saves_last_code_error=record.settings.saveLastCodeError,
        ),
        instance_label=record.id,
        display_name=record.name,
        owner_id=record.owner_id,
    )
