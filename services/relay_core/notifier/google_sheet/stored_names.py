"""The stored names of a notifier's file and sheet, kept as Google gives them.

The names are for display only: rows go to the file and the sheet by their
ids, and both can be renamed at Google. A write reads the current names just
before it, so that is where a new name is found.
"""

import dataclasses
import logging
import sqlite3

from pydantic import ValidationError

from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers, StoreCorruptError
from relay_core.encryption.stored_value import StoredValueError
from relay_core.owner_id import OwnerId
from relay_core.versioned_db import SchemaVersionError

from .settings import GoogleSheetSettings
from .sheet_access import CheckedSheet, SheetTarget

log = logging.getLogger("notifier.google_sheet")


def _rename_in_row(
    notifiers: OwnedNotifiers, notifier_id: str, target: SheetTarget, names: CheckedSheet,
) -> NotifierRow | None:
    """Return the notifier's row with *names* in its settings. None when there is nothing to store.

    Raises:
        StoreCorruptError: When the stored notifier cannot be read.
        ValidationError: When the stored settings are invalid.
    """
    row = notifiers.get_notifier(notifier_id)
    if row is None or row.type != "google_sheet":
        return None
    settings = GoogleSheetSettings.model_validate_json(row.settings_json)
    stored_target = SheetTarget(
        connection_id=settings.connectionId, file_id=settings.fileId, sheet_id=settings.sheetId,
    )
    stored_names = CheckedSheet(file_name=settings.fileName, sheet_name=settings.sheetName)
    if stored_target != target or stored_names == names:
        return None
    renamed = settings.model_copy(update={
        "fileName": names.file_name, "sheetName": names.sheet_name,
    })
    return dataclasses.replace(row, settings_json=renamed.model_dump_json())


def store_names_given_by_google(
    owner_id: OwnerId, notifier_id: str, target: SheetTarget, names: CheckedSheet,
) -> None:
    """Store *names* for the notifier, when they are not the stored ones.

    Only while the notifier still writes to *target*: its owner may have
    chosen another file or sheet since the names were read. Nothing else of
    the notifier changes. Blocking (SQLite). Never raises: a name that is out
    of date keeps no row from being written.
    """
    try:
        with connect() as conn:
            notifiers = OwnedNotifiers(conn, owner_id)
            # First without the write lock: a notifier that was built before
            # the names were stored asks at each of its writes.
            if _rename_in_row(notifiers, notifier_id, target, names) is None:
                return
            # Then the read and the write in one transaction: a save of the
            # notifier is either before both or after both.
            conn.execute("BEGIN IMMEDIATE")
            renamed = _rename_in_row(notifiers, notifier_id, target, names)
            if renamed is None:
                return
            # Commits.
            notifiers.update_notifier(renamed)
    except (
        sqlite3.Error, OSError, SchemaVersionError, StoreCorruptError, StoredValueError,
        ValidationError,
    ) as exc:
        # The type only: the message of a ValidationError quotes the settings.
        log.warning(
            "Notifier %s: the new name of its file or sheet could not be stored (%s)",
            notifier_id, type(exc).__name__,
        )
        return
    log.info("Notifier %s: the new name of its file or sheet is stored", notifier_id)
