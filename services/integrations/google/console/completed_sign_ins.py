"""What a completed Google sign-in does, and what its user is told.

Whichever way it began, the account works again: the trades that wait for its
notifiers are tried at once. Everything here blocks (SQLite, HTTP): it runs
in the threads for the calls to Google.

The connection is stored first. Notifiers that cannot be read afterwards do
not fail the sign-in: the answer names none of them.
"""

from collections.abc import Sequence

from integrations.google.account_notifiers import (
    find_files_to_ask_for,
    list_notifiers_of_connection_if_readable,
    try_waiting_trades_of_notifiers,
)
from integrations.google.connections import GoogleConnections, SignInCode
from integrations.google.drive import Spreadsheet
from integrations.google.user_messages import FILE_NOT_CHECKED
from relay_core.console.api import to_iso
from relay_core.console.models import (
    GoogleConnectionNotifier,
    GoogleConnectionView,
    GoogleFileProblem,
    GoogleSignInResult,
    GoogleSpreadsheet,
)
from relay_core.console_db.google_connections import GoogleConnectionRow
from relay_core.notifier.google_sheet.record import GoogleSheetRecord
from relay_core.owner_id import OwnerId


def to_connection_view(
    row: GoogleConnectionRow, notifiers: Sequence[GoogleSheetRecord],
) -> GoogleConnectionView:
    """*notifiers* are those that write through the connection *row*."""
    return GoogleConnectionView(
        id=row.id,
        email=row.email,
        createdAt=to_iso(row.created_at),
        connectedAt=to_iso(row.connected_at),
        endedAt=None if row.ended_at is None else to_iso(row.ended_at),
        notifiers=[
            GoogleConnectionNotifier(id=notifier.id, name=notifier.name)
            for notifier in notifiers
        ],
    )


def to_spreadsheet_view(spreadsheet: Spreadsheet) -> GoogleSpreadsheet:
    return GoogleSpreadsheet(id=spreadsheet.id, name=spreadsheet.name)


# Ends the log line about notifiers that cannot be read.
_WITHOUT_NOTIFIERS = (
    "the connection is stored, their waiting trades are tried on schedule, "
    "and their files are not checked"
)


def complete_spreadsheet_choice(
    connections: GoogleConnections, owner_id: OwnerId, sign_in: SignInCode, *, file_id: str,
) -> GoogleSignInResult:
    """Store the account and check the picked file. Raises as ``connect_account``."""
    row, spreadsheet = connections.connect_account(owner_id, sign_in, file_id=file_id)
    # The account can have had notifiers already, and an access that had ended.
    notifiers = list_notifiers_of_connection_if_readable(
        owner_id, row.id, consequence=_WITHOUT_NOTIFIERS,
    )
    try_waiting_trades_of_notifiers(owner_id, notifiers)
    return GoogleSignInResult(
        connection=to_connection_view(row, notifiers),
        spreadsheet=to_spreadsheet_view(spreadsheet),
        fileProblems=[],
    )


def complete_reconnection(
    connections: GoogleConnections, owner_id: OwnerId, sign_in: SignInCode, *, connection_id: str,
) -> GoogleSignInResult:
    """Repair the connection, then check the file of each of its notifiers.

    Google does not say whether the access to a file survives the end of a
    grant, and the user may have left some of the files out. The picked files
    are not looked at: the check with the new token says more.

    Raises as ``reconnect_account``, and ``ConnectionNotFoundError`` or
    ``ConnectionEndedError`` when the account was disconnected, or its access
    ended, during the checks.
    """
    row = connections.reconnect_account(owner_id, sign_in, connection_id=connection_id)
    notifiers = list_notifiers_of_connection_if_readable(
        owner_id, connection_id, consequence=_WITHOUT_NOTIFIERS,
    )
    try_waiting_trades_of_notifiers(owner_id, notifiers)
    checked = connections.check_files(
        owner_id, connection_id, find_files_to_ask_for(notifiers),
    )
    return GoogleSignInResult(
        connection=to_connection_view(row, notifiers),
        spreadsheet=None,
        fileProblems=_find_file_problems(notifiers, checked),
    )


def _find_file_problems(
    notifiers: Sequence[GoogleSheetRecord], checked: dict[str, str | None],
) -> list[GoogleFileProblem]:
    """*checked* is what ``check_files`` returned."""
    problems = []
    for notifier in notifiers:
        was_checked = notifier.settings.fileId in checked
        message = checked.get(notifier.settings.fileId, FILE_NOT_CHECKED)
        if message is not None:
            problems.append(GoogleFileProblem(
                notifierId=notifier.id, notifierName=notifier.name,
                wasChecked=was_checked, message=message,
            ))
    return problems
