"""Google Sheets: the sheets of a spreadsheet, and adding rows to one."""

import re
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass, field

from pydantic import Field

from relay_core.user_code_sandbox.reply import Cell

from .date_cells import convert_iso_date
from .drive import FILE_ID_PATTERN, FILE_NOT_REACHABLE, FILE_VIEW_ONLY
from .errors import (
    AccessTokenRefusedError,
    FileRefusedError,
    GoogleAnswerCutOffError,
    GoogleError,
    GoogleNoAnswerError,
    GoogleTooManyRequestsError,
    GoogleUnavailableError,
    RowsRefusedError,
    SheetRefusedError,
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

_SHEET_FIELDS = (
    "sheets(properties(sheetId,title,sheetType,hidden),"
    "protectedRanges(range,warningOnly,requestingUserCanEdit))"
)

# How long Google may take to add rows. It ends a request of its own after 180 s.
APPEND_DEADLINE_S = 60.0

# To a write, these can come from a server in front of the one that adds rows,
# after the rows were added. A 500 counts as an answer: no row was added.
_STATUSES_THAT_MAY_FOLLOW_A_WRITE = frozenset({502, 503, 504})

SHEET_NOT_FOUND = "This sheet is gone, or it cannot hold rows. Choose another sheet"
SHEET_PROTECTED = (
    "This sheet is protected: this Google account cannot add rows to it. Ask the owner of the "
    "file for the right to edit the sheet, or choose another one"
)


@dataclass(frozen=True, slots=True)
class FileSheet:
    # Never changes, whatever the sheet is renamed to.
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


def list_sheets(
    access_token: str, file_id: str, *, deadline_s: float = DEADLINE_S,
) -> list[FileSheet]:
    """Return the sheets rows can be written to, in the order of the spreadsheet.

    A sheet that holds only a chart or a connected data source is left out.
    The caller has checked *file_id* (``drive.check_spreadsheet``).

    Raises:
        FileRefusedError: When the file cannot be reached.
        AccessTokenRefusedError, GoogleClientRefusedError,
        GoogleUnavailableError: See ``errors``.
    """
    answer = send_to_google(
        "GET", f"{SHEETS_URL}/{file_id}", access_token=access_token,
        params={"fields": _SHEET_FIELDS}, deadline_s=deadline_s,
    )
    if not answer.is_success:
        raise api_error(answer) or FileRefusedError(FILE_NOT_REACHABLE)
    return [
        FileSheet(
            id=sheet.properties.sheetId,
            title=sheet.properties.title,
            is_hidden=sheet.properties.hidden,
            is_protected=any(_prevents_new_rows(item) for item in sheet.protectedRanges),
        )
        for sheet in parse_answer(_SpreadsheetAnswer, answer).sheets
        if sheet.properties.sheetType == "GRID"
    ]


def check_sheet(
    access_token: str, file_id: str, sheet_id: int, *, deadline_s: float = DEADLINE_S,
) -> FileSheet:
    """Check that rows can be added to the sheet *sheet_id*, and return it.

    Raises:
        SheetRefusedError: Otherwise. It tells the user why.
        Others: As ``list_sheets``.
    """
    for sheet in list_sheets(access_token, file_id, deadline_s=deadline_s):
        if sheet.id == sheet_id:
            if sheet.is_protected:
                raise SheetRefusedError(SHEET_PROTECTED)
            return sheet
    raise SheetRefusedError(SHEET_NOT_FOUND)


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


def _build_first_column_range(title: str) -> str:
    """The first column of the sheet *title*, as the Sheets API names it."""
    quoted_title = title.replace("'", "''")
    return f"'{quoted_title}'!A:A"


def _insert_below_first_column(
    access_token: str, file_id: str, title: str, rows: Sequence[Sequence[Cell]],
    *, deadline_s: float,
) -> GoogleAnswer:
    """Insert *rows* below the rows that Google finds from the first column.

    ``INSERT_ROWS`` moves what is below down. Without it, Google writes over it.
    """
    first_column = urllib.parse.quote(_build_first_column_range(title), safe="")
    return send_to_google(
        "POST", f"{SHEETS_URL}/{file_id}/values/{first_column}:append",
        access_token=access_token,
        # RAW: each value is stored as it is, so a text that looks like a formula stays text.
        params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
        json_body={"values": rows},
        deadline_s=deadline_s,
    )


def _add_below_last_cell(
    access_token: str, file_id: str, sheet_id: int, rows: Sequence[Sequence[Cell]],
    *, deadline_s: float,
) -> GoogleAnswer:
    """Add *rows* below the last cell of the sheet that holds anything, in any column.

    A formula that fills a whole column counts, even where it shows nothing.
    """
    return send_to_google(
        "POST", f"{SHEETS_URL}/{file_id}:batchUpdate", access_token=access_token,
        json_body={"requests": [{"appendCells": {
            "sheetId": sheet_id,
            "rows": [{"values": [_to_cell_data(cell) for cell in row]} for row in rows],
            # The values only: the user's formatting stays.
            "fields": "userEnteredValue",
        }}]},
        deadline_s=deadline_s,
    )


def _has_value_in_first_column(rows: Sequence[Sequence[Cell]]) -> bool:
    """Whether one of *rows* at least has a value in the first column."""
    return any(row and row[0] not in (None, "") for row in rows)


def append_rows(
    access_token: str, file_id: str, sheet: FileSheet, rows: Sequence[Sequence[Cell]],
    *, deadline_s: float = APPEND_DEADLINE_S,
) -> None:
    """Add *rows* to *sheet*, below its last row that is filled from the first column.

    Rows that leave the first column empty go below the last cell that holds
    anything instead: in a sheet whose first column was never used, Google
    would insert them above the header.

    The text of an ISO date becomes a date (``date_cells``). Every other cell
    is written as it is.

    One request, which Google applies completely or not at all. It has no way
    to recognise a request it was sent before: sent again, the rows are added
    again. Without rows, nothing is sent: the token and the sheet are not
    checked.

    *sheet* comes from ``check_sheet``, just before: Google finds it by its
    title here, and refuses the rows when no sheet has that title any more.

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
    rows = [[convert_iso_date(cell) for cell in row] for row in rows]
    try:
        if _has_value_in_first_column(rows):
            answer = _insert_below_first_column(
                access_token, file_id, sheet.title, rows, deadline_s=deadline_s,
            )
        else:
            answer = _add_below_last_cell(
                access_token, file_id, sheet.id, rows, deadline_s=deadline_s,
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
    if status == 429:
        return GoogleTooManyRequestsError(description)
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
