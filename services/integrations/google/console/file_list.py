"""The files a user can choose from: those their Google accounts gave RelayPort.

One operation for all the accounts of the user, so that opening a form takes
one place in the queue of calls to Google. It blocks (SQLite, HTTP).
"""

import logging

from integrations.google.connections import GoogleConnections
from integrations.google.errors import (
    ConnectionEndedError,
    ConnectionNotFoundError,
    GoogleClientRefusedError,
    GoogleUnavailableError,
)
from integrations.google.time_limit import TimeLimit
from integrations.google.user_messages import ACCESS_ENDED, CLIENT_REFUSED, GOOGLE_UNAVAILABLE
from relay_core.console.models import GoogleAccountFiles, GoogleFileListResponse, GoogleListedFile
from relay_core.console_db.google_connections import GoogleConnectionRow
from relay_core.owner_id import OwnerId

log = logging.getLogger("console.google.files")

# For all the accounts together. The user waits for it.
_FILE_LIST_LIMIT_S = 20.0


def _list_files_of_account(
    connections: GoogleConnections, owner_id: OwnerId, row: GoogleConnectionRow, limit: TimeLimit,
) -> GoogleAccountFiles | None:
    """None when the account was disconnected meanwhile."""
    def fail(message: str) -> GoogleAccountFiles:
        return GoogleAccountFiles(
            connectionId=row.id, email=row.email, files=[], isComplete=False, error=message,
        )

    try:
        listed = connections.list_files(owner_id, row.id, limit=limit)
    except ConnectionNotFoundError:
        return None
    except ConnectionEndedError:
        return fail(ACCESS_ENDED)
    except GoogleClientRefusedError:
        # Logged, and the host told, where it was found.
        return fail(CLIENT_REFUSED)
    except GoogleUnavailableError as exc:
        log.warning("Google connection %s: its files could not be listed (%s)", row.id, exc)
        return fail(GOOGLE_UNAVAILABLE)
    return GoogleAccountFiles(
        connectionId=row.id,
        email=row.email,
        files=[
            GoogleListedFile(id=file.id, name=file.name, isViewOnly=file.is_view_only)
            for file in listed.spreadsheets
        ],
        isComplete=listed.is_complete,
        error=None,
    )


def list_files_of_accounts(
    connections: GoogleConnections, owner_id: OwnerId,
) -> GoogleFileListResponse:
    """List the files of every account that works. One that fails does not hide the others.

    Raises:
        GoogleNotConfiguredError: When this deployment has no Google client.
    """
    limit = TimeLimit(_FILE_LIST_LIMIT_S)
    accounts = [
        _list_files_of_account(connections, owner_id, row, limit)
        for row in connections.list_connections(owner_id)
        if row.ended_at is None
    ]
    return GoogleFileListResponse(accounts=[item for item in accounts if item is not None])
