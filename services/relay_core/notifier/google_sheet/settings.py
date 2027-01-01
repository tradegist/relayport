"""What is stored for a Google Sheet notifier.

!! UI CONTRACT — ``GoogleSheetSettings`` is also what the console API returns
!! (``relay_core.console.models``), so it is exported to TypeScript by
!! ``make types``. Run it after changing it.

Defined here, with the notifier it configures, because the console db stores
it and the engines read it back. All of it is stored encrypted.
"""

from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
)

from relay_core.user_code_sandbox.client import UserCodeRequestError, check_code_can_be_sent

from ..queued_notifier import MAX_KEEP_UNSENT_DAYS


def _check_sandbox_code(code: str) -> str:
    if not code.strip():
        raise ValueError("Write the code that returns the cells of a trade")
    try:
        check_code_can_be_sent(code)
    except UserCodeRequestError as exc:
        raise ValueError(str(exc)) from None
    return code


GoogleConnectionId = Annotated[str, StringConstraints(min_length=1, max_length=64)]
GoogleFileId = Annotated[str, StringConstraints(min_length=1, max_length=200)]
# Google's id of a sheet: a whole number of 32 bits, which renaming does not change.
GoogleSheetId = Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)]
# The body of a JavaScript function that returns the cells of one trade.
SandboxCode = Annotated[str, AfterValidator(_check_sandbox_code)]
KeepUnsentDays = Annotated[int, Field(strict=True, ge=0, le=MAX_KEEP_UNSENT_DAYS)]


class GoogleSheetChoice(BaseModel):
    """What the user chooses. The browser sends it, so nothing in it is trusted."""

    # No validation error may quote the code or an id.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # The connected Google account that writes.
    connectionId: GoogleConnectionId
    fileId: GoogleFileId = Field(repr=False)
    sheetId: GoogleSheetId
    sandboxCode: SandboxCode = Field(repr=False)
    # How long a trade that could not be written is kept and tried again. 0:
    # it is sent once and never stored.
    keepUnsentDays: KeepUnsentDays
    # Whether the last error of the code is kept for the owner, also with 0
    # days. It can quote values of a trade.
    saveLastCodeError: StrictBool


class GoogleSheetSettings(GoogleSheetChoice):
    """The user's choice, with the names Google gave when it was checked."""

    # For display only: a file or a sheet can be renamed.
    fileName: str = Field(repr=False)
    sheetName: str = Field(repr=False)


class NoSecrets(BaseModel):
    """What this type stores as secrets: nothing. The token is the connection's."""

    model_config = ConfigDict(extra="forbid")
