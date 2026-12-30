"""Google Sheets: the tabs of a spreadsheet, and adding rows to one."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from pydantic import Field

from relay_core.user_code_sandbox.reply import Cell

from .drive import FILE_ID_PATTERN, FILE_NOT_REACHABLE, FILE_VIEW_ONLY
from .errors import (
    AccessTokenRefusedError,
    FileRefusedError,
    GoogleAnswerCutOffError,
    GoogleError,
    GoogleNoAnswerError,
    GoogleUnavailableError,
    RowsRefusedError,
    TabRefusedError,
)
from .http_client import (
    DEADLINE_S,
    GoogleAnswer,
    GoogleModel,
    api_error,
    parse_answer,
    send_to_google,
)

SHEETS_URL = "https://sheets.googleapis.com/v4/spreadsheets"

_TAB_FIELDS = (
    "sheets(properties(sheetId,title,sheetType,hidden),"
    "protectedRanges(range,warningOnly,requestingUserCanEdit))"
)

# How long Google may take to add rows. It ends a request of its own after 180 s.
APPEND_DEADLINE_S = 60.0

# To a write, these can come from a server in front of the one that adds rows,
# after the rows were added. A 500 counts as an answer: no row was added.
_STATUSES_THAT_MAY_FOLLOW_A_WRITE = frozenset({502, 503, 504})

TAB_NOT_FOUND = "This tab is gone, or it cannot hold rows. Choose another tab"
TAB_PROTECTED = (
    "This tab is protected: this Google account cannot add rows to it. Ask the owner of the "
    "Google Sheet for the right to edit the tab, or choose another one"
)


@dataclass(frozen=True, slots=True)
class SheetTab:
    # Never changes, whatever the tab is renamed to.
    id: int
    title: str = field(repr=False)
    is_hidden: bool
    # Rows cannot be added at the bottom with this Google account.
    is_protected: bool


# Google leaves out a field that is false or 0.


class _Properties(GoogleModel):
    sheetId: int = 0
    title: str
    sheetType: str
    hidden: bool = False


class _Range(GoogleModel):
    # Absent when the range has no last row: it then covers new rows too.
    endRowIndex: int | None = None


class _ProtectedRange(GoogleModel):
    range: _Range = _Range()
    warningOnly: bool = False
    requestingUserCanEdit: bool = False


class _Sheet(GoogleModel):
    properties: _Properties
    protectedRanges: list[_ProtectedRange] = Field(default_factory=list)


class _SpreadsheetAnswer(GoogleModel):
    sheets: list[_Sheet] = Field(default_factory=list)


def _prevents_new_rows(protected: _ProtectedRange) -> bool:
    return (
        protected.range.endRowIndex is None
        and not protected.warningOnly
        and not protected.requestingUserCanEdit
    )


def list_tabs(
    access_token: str, file_id: str, *, deadline_s: float = DEADLINE_S,
) -> list[SheetTab]:
    """Return the tabs rows can be written to, in the order of the spreadsheet.

    A tab that holds only a chart or a connected data source is left out.
    The caller has checked *file_id* (``drive.check_spreadsheet``).

    Raises:
        FileRefusedError: When the file cannot be reached.
        AccessTokenRefusedError, GoogleClientRefusedError,
        GoogleUnavailableError: See ``errors``.
    """
    answer = send_to_google(
        "GET", f"{SHEETS_URL}/{file_id}", access_token=access_token,
        params={"fields": _TAB_FIELDS}, deadline_s=deadline_s,
    )
    if not answer.is_success:
        raise api_error(answer) or FileRefusedError(FILE_NOT_REACHABLE)
    return [
        SheetTab(
            id=sheet.properties.sheetId,
            title=sheet.properties.title,
            is_hidden=sheet.properties.hidden,
            is_protected=any(_prevents_new_rows(item) for item in sheet.protectedRanges),
        )
        for sheet in parse_answer(_SpreadsheetAnswer, answer).sheets
        if sheet.properties.sheetType == "GRID"
    ]


def check_tab(
    access_token: str, file_id: str, tab_id: int, *, deadline_s: float = DEADLINE_S,
) -> SheetTab:
    """Check that rows can be added to the tab *tab_id*, and return it.

    Raises:
        TabRefusedError: Otherwise. It tells the user why.
        Others: As ``list_tabs``.
    """
    for tab in list_tabs(access_token, file_id, deadline_s=deadline_s):
        if tab.id == tab_id:
            if tab.is_protected:
                raise TabRefusedError(TAB_PROTECTED)
            return tab
    raise TabRefusedError(TAB_NOT_FOUND)


def _to_cell_data(cell: Cell) -> dict[str, object]:
    """One cell as the Sheets API takes it.

    Text is a ``stringValue``, never a ``formulaValue``: a value from a
    broker must not run as a formula.
    """
    if cell is None:
        return {}
    # Before the numbers: a bool is an int in Python.
    if isinstance(cell, bool):
        return {"userEnteredValue": {"boolValue": cell}}
    if isinstance(cell, str):
        return {"userEnteredValue": {"stringValue": cell}}
    return {"userEnteredValue": {"numberValue": cell}}


def append_rows(
    access_token: str, file_id: str, tab_id: int, rows: Sequence[Sequence[Cell]],
    *, deadline_s: float = APPEND_DEADLINE_S,
) -> None:
    """Add *rows* below the last row of a tab that holds anything.

    One request, which Google applies completely or not at all. It has no way
    to recognise a request it was sent before: sent again, the rows are added
    again. Without rows, nothing is sent: the token and the tab are not
    checked.

    Raises:
        GoogleNotReachedError: Nothing was sent.
        GoogleNoAnswerError: The rows may have been added: no answer came, or
            a 502, 503 or 504.
        GoogleError: Any other one: Google answered and did not add them.
            ``RowsRefusedError`` and ``FileRefusedError`` are the user's to fix.
    """
    if re.fullmatch(FILE_ID_PATTERN, file_id) is None:
        raise FileRefusedError(FILE_NOT_REACHABLE)
    if not rows:
        return
    try:
        answer = send_to_google(
            "POST", f"{SHEETS_URL}/{file_id}:batchUpdate", access_token=access_token,
            json_body={"requests": [{"appendCells": {
                "sheetId": tab_id,
                "rows": [{"values": [_to_cell_data(cell) for cell in row]} for row in rows],
                # The values only: the user's formatting stays.
                "fields": "userEnteredValue",
            }}]},
            deadline_s=deadline_s,
        )
    except GoogleAnswerCutOffError as exc:
        # The status is the answer, and what follows it is not needed.
        if 200 <= exc.status < 300:
            return
        raise _append_error_from_status(exc.status) from None
    if not answer.is_success:
        raise _append_error(answer)


def _append_error_from_status(status: int) -> GoogleError:
    """What a refusal means when the reason that came with it was lost."""
    description = f"HTTP {status} without its reason"
    if status == 401:
        return AccessTokenRefusedError(description)
    if status in _STATUSES_THAT_MAY_FOLLOW_A_WRITE:
        return GoogleNoAnswerError(description)
    return GoogleUnavailableError(description)


def _append_error(answer: GoogleAnswer) -> GoogleError:
    if answer.status in _STATUSES_THAT_MAY_FOLLOW_A_WRITE:
        return GoogleNoAnswerError(f"HTTP {answer.status}")
    error = api_error(answer)
    if error is None:
        return FileRefusedError(
            FILE_VIEW_ONLY if answer.status == 403 else FILE_NOT_REACHABLE,
        )
    if answer.status == 400 and isinstance(error, GoogleUnavailableError):
        return RowsRefusedError("HTTP 400")
    return error
