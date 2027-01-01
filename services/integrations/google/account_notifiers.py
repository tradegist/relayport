"""The Google Sheet notifiers that write through a connected Google account.

They are the core's. Every function here reads those of one owner only, and
blocks (SQLite): call it from a worker thread.
"""

import logging
import sqlite3
from collections.abc import Iterable, Mapping

from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import OwnedNotifiers, StoreCorruptError
from relay_core.deliveries.trade_queue.notifier_changes import try_waiting_trades_at_once
from relay_core.notifier.google_sheet.record import GoogleSheetRecord, to_sheet_target
from relay_core.notifier.google_sheet.sheet_access import CheckedSheet
from relay_core.notifier.google_sheet.stored_names import store_names_given_by_google
from relay_core.notifier.records import load_records
from relay_core.owner_id import OwnerId
from relay_core.versioned_db import SchemaVersionError

log = logging.getLogger("google.account_notifiers")

# The files of a reconnection: those Google's window offers, and those that are
# checked after it. Each one makes the address of the window longer and costs
# a request.
MAX_FILES_OF_A_RECONNECTION = 20


def read_notifiers_by_connection(
    conn: sqlite3.Connection, owner_id: OwnerId,
) -> dict[str, list[GoogleSheetRecord]]:
    """Return the owner's Google Sheet notifiers by connection id, oldest first.

    *conn* is a connection to the console db, opened in this thread. A
    connection that no notifier uses is left out. One that was disconnected is
    still named by its notifiers.

    Only the Google Sheet notifiers are read: the owner's notifiers of another
    type are not decrypted, and one of them that cannot be read back changes
    nothing here.

    Raises:
        sqlite3.Error: When the console db cannot be read.
        StoreCorruptError: When a stored Google Sheet notifier of the owner
            cannot be read back.
    """
    rows = OwnedNotifiers(conn, owner_id).list_notifiers_of_type(GoogleSheetRecord.type)
    records = load_records(rows)
    by_connection: dict[str, list[GoogleSheetRecord]] = {}
    for record in records:
        if isinstance(record, GoogleSheetRecord):
            by_connection.setdefault(record.settings.connectionId, []).append(record)
    return by_connection


def list_notifiers_by_connection(owner_id: OwnerId) -> dict[str, list[GoogleSheetRecord]]:
    """``read_notifiers_by_connection`` on a connection of its own."""
    with connect() as conn:
        return read_notifiers_by_connection(conn, owner_id)


def list_notifiers_of_connection(
    owner_id: OwnerId, connection_id: str,
) -> list[GoogleSheetRecord]:
    return list_notifiers_by_connection(owner_id).get(connection_id, [])


def list_notifiers_of_connection_if_readable(
    owner_id: OwnerId, connection_id: str, *, consequence: str,
) -> list[GoogleSheetRecord]:
    """Return the notifiers of a connection, or none when they cannot be read.

    For a sign-in, which must not fail because of a notifier. One stored
    Google Sheet notifier of the owner that cannot be read hides them all;
    one of another type hides none. *consequence*
    ends the log line: what the caller does without them. Never raises.
    """
    try:
        return list_notifiers_of_connection(owner_id, connection_id)
    except (sqlite3.Error, OSError, SchemaVersionError, StoreCorruptError) as exc:
        # The type only: the message can hold a file path.
        log.error(
            "Google connection %s: its notifiers could not be read (%s) — %s",
            connection_id, type(exc).__name__, consequence,
        )
        return []


def store_names_of_file(
    owner_id: OwnerId, connection_id: str, file_id: str, *,
    file_name: str, sheet_names: Mapping[int, str],
) -> None:
    """Store what Google now calls a file and its sheets, for the notifiers that write to it.

    For the owner's notifiers of the connection and the file. One whose sheet
    is not among *sheet_names* (by sheet id) keeps the name of its sheet.
    Never raises: the names are for display.
    """
    notifiers = list_notifiers_of_connection_if_readable(
        owner_id, connection_id, consequence="the names of its files stay as they are stored",
    )
    for notifier in notifiers:
        settings = notifier.settings
        if settings.fileId != file_id:
            continue
        names = CheckedSheet(
            file_name=file_name,
            sheet_name=sheet_names.get(settings.sheetId, settings.sheetName),
        )
        if names != CheckedSheet(file_name=settings.fileName, sheet_name=settings.sheetName):
            store_names_given_by_google(owner_id, notifier.id, to_sheet_target(settings), names)


def find_files_to_ask_for(notifiers: Iterable[GoogleSheetRecord]) -> list[str]:
    """Return the ids of the files of *notifiers*, each once.

    At most ``MAX_FILES_OF_A_RECONNECTION``, those of enabled notifiers first.
    """
    enabled_first = sorted(notifiers, key=lambda notifier: not notifier.enabled)
    file_ids = dict.fromkeys(notifier.settings.fileId for notifier in enabled_first)
    return list(file_ids)[:MAX_FILES_OF_A_RECONNECTION]


def try_waiting_trades_of_notifiers(
    owner_id: OwnerId, notifiers: Iterable[GoogleSheetRecord],
) -> None:
    """Have the trades that wait for *notifiers* tried now. Never raises."""
    for notifier in notifiers:
        try_waiting_trades_at_once(owner_id, notifier.id, keep_unsent_days=None)
