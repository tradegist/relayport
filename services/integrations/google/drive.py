"""Google Drive: which account signed in, the files it gave, and the check of one."""

import re
from dataclasses import dataclass, field

from .errors import FileRefusedError, GoogleUnavailableError
from .http_client import DEADLINE_S, GoogleModel, api_error, parse_answer, send_to_google
from .oauth import SPREADSHEET_MIME_TYPE
from .time_limit import TimeLimit

DRIVE_URL = "https://www.googleapis.com/drive/v3"

# What a file id can hold. It becomes a part of an address.
FILE_ID_PATTERN = r"^[A-Za-z0-9_-]{10,200}$"

# A page can hold fewer files than asked for, also when others follow.
_FILES_PER_PAGE = 200
_MAX_FILE_PAGES = 5

FILE_NOT_REACHABLE = (
    "RelayPort cannot open this file: it is gone, or it was not chosen in Google's window. "
    "Choose the file again"
)
FILE_VIEW_ONLY = (
    "This Google account can only view this Google Sheet. Ask its owner for the right "
    "to edit it, or choose another one"
)


@dataclass(frozen=True, slots=True)
class GoogleAccount:
    # Google's permanent id of the account. An email address can change hands.
    id: str = field(repr=False)
    email: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class Spreadsheet:
    """A file that was checked: a spreadsheet the account can write to."""

    id: str = field(repr=False)
    name: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ListedSpreadsheet:
    """A spreadsheet as Google lists it. It is checked when it is chosen."""

    id: str = field(repr=False)
    name: str = field(repr=False)
    # Rows cannot be added with this Google account.
    is_view_only: bool


@dataclass(frozen=True, slots=True)
class SpreadsheetList:
    spreadsheets: list[ListedSpreadsheet]
    # False when Google had more than was read.
    is_complete: bool


class _User(GoogleModel):
    permissionId: str
    emailAddress: str


class _About(GoogleModel):
    user: _User


class _Capabilities(GoogleModel):
    canEdit: bool = False
    # False while the content is locked, for someone who may edit too.
    canModifyContent: bool = False


class _File(GoogleModel):
    id: str
    name: str
    mimeType: str
    trashed: bool
    capabilities: _Capabilities


class _ListedFile(GoogleModel):
    id: str
    name: str
    capabilities: _Capabilities


class _FileListAnswer(GoogleModel):
    files: list[_ListedFile]
    nextPageToken: str | None = None


def get_account(access_token: str) -> GoogleAccount:
    """Return the account *access_token* belongs to.

    Raises:
        AccessTokenRefusedError, GoogleClientRefusedError,
        GoogleUnavailableError: See ``errors``.
    """
    answer = send_to_google(
        "GET", f"{DRIVE_URL}/about", access_token=access_token,
        params={"fields": "user(permissionId,emailAddress)"},
    )
    if not answer.is_success:
        raise api_error(answer) or GoogleUnavailableError(
            f"HTTP {answer.status} when asked for the account",
        )
    user = parse_answer(_About, answer).user
    return GoogleAccount(id=user.permissionId, email=user.emailAddress)


def _can_be_written_to(capabilities: _Capabilities) -> bool:
    return capabilities.canEdit and capabilities.canModifyContent


def list_spreadsheets(access_token: str, *, limit: TimeLimit) -> SpreadsheetList:
    """Return the spreadsheets the account gave RelayPort, the last changed first.

    With the scope ``drive.file`` Google knows of no other file. Those in the
    bin are left out.

    Raises:
        AccessTokenRefusedError, GoogleClientRefusedError,
        GoogleUnavailableError: See ``errors``. The last one also when the
            time is up.
    """
    params = {
        "q": f"mimeType = '{SPREADSHEET_MIME_TYPE}' and trashed = false",
        "orderBy": "modifiedTime desc",
        "fields": "nextPageToken,files(id,name,capabilities(canEdit,canModifyContent))",
        "pageSize": str(_FILES_PER_PAGE),
        # The files of shared drives too.
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    }
    # By id: a file whose place changes between two pages can be on both.
    spreadsheets: dict[str, ListedSpreadsheet] = {}
    for _ in range(_MAX_FILE_PAGES):
        answer = send_to_google(
            "GET", f"{DRIVE_URL}/files", access_token=access_token, params=params,
            deadline_s=limit.request_deadline_s(),
        )
        if not answer.is_success:
            raise api_error(answer) or GoogleUnavailableError(
                f"HTTP {answer.status} when asked for the files",
            )
        page = parse_answer(_FileListAnswer, answer)
        for file in page.files:
            spreadsheets.setdefault(file.id, ListedSpreadsheet(
                id=file.id, name=file.name,
                is_view_only=not _can_be_written_to(file.capabilities),
            ))
        if page.nextPageToken is None:
            return SpreadsheetList(list(spreadsheets.values()), is_complete=True)
        params["pageToken"] = page.nextPageToken
    return SpreadsheetList(list(spreadsheets.values()), is_complete=False)


def check_spreadsheet(
    access_token: str, file_id: str, *, deadline_s: float = DEADLINE_S,
) -> Spreadsheet:
    """Check that *file_id* is a spreadsheet the account can write to.

    The id comes from the browser and is not trusted. Google accepts rows
    for a file in the bin, so only this check refuses one.

    Raises:
        FileRefusedError: Otherwise. It tells the user why.
        AccessTokenRefusedError, GoogleClientRefusedError,
        GoogleUnavailableError: See ``errors``.
    """
    if re.fullmatch(FILE_ID_PATTERN, file_id) is None:
        raise FileRefusedError(FILE_NOT_REACHABLE)
    answer = send_to_google(
        "GET", f"{DRIVE_URL}/files/{file_id}", access_token=access_token,
        params={
            "fields": "id,name,mimeType,trashed,capabilities(canEdit,canModifyContent)",
            "supportsAllDrives": "true",
        },
        deadline_s=deadline_s,
    )
    if not answer.is_success:
        raise api_error(answer) or FileRefusedError(FILE_NOT_REACHABLE)
    file = parse_answer(_File, answer)
    if file.mimeType != SPREADSHEET_MIME_TYPE:
        raise FileRefusedError("This file is not a Google Sheet. Choose a Google Sheet")
    if file.trashed:
        raise FileRefusedError("This Google Sheet is in the bin. Restore it or choose another one")
    if not _can_be_written_to(file.capabilities):
        raise FileRefusedError(FILE_VIEW_ONLY)
    return Spreadsheet(id=file.id, name=file.name)
