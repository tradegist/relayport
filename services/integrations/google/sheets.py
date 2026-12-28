"""Google Sheets: the tabs of a spreadsheet."""

from dataclasses import dataclass, field

from pydantic import Field

from .drive import FILE_NOT_REACHABLE
from .errors import FileRefusedError
from .http_client import GoogleModel, api_error, parse_answer, send_to_google

SHEETS_URL = "https://sheets.googleapis.com/v4/spreadsheets"

_TAB_FIELDS = (
    "sheets(properties(sheetId,title,sheetType,hidden),"
    "protectedRanges(range,warningOnly,requestingUserCanEdit))"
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


def list_tabs(access_token: str, file_id: str) -> list[SheetTab]:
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
        params={"fields": _TAB_FIELDS},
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
