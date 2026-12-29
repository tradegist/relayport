"""Google Drive: which account signed in, and the check of a picked file."""

import re
from dataclasses import dataclass, field

from .errors import FileRefusedError, GoogleUnavailableError
from .http_client import DEADLINE_S, GoogleModel, api_error, parse_answer, send_to_google
from .oauth import SPREADSHEET_MIME_TYPE

DRIVE_URL = "https://www.googleapis.com/drive/v3"

# What a file id can hold. It becomes a part of an address.
FILE_ID_PATTERN = r"^[A-Za-z0-9_-]{10,200}$"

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
    if not file.capabilities.canEdit or not file.capabilities.canModifyContent:
        raise FileRefusedError(FILE_VIEW_ONLY)
    return Spreadsheet(id=file.id, name=file.name)
