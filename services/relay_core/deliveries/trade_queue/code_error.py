"""The last error of a notifier's code, as the trade queue keeps it for its owner.

One per notifier, so that its owner can see why a trade was not written. It
names a trade, and its message can quote anything the code read, so it is stored
encrypted and never logged or emailed. No type of notifier is named here: each
one that runs its owner's code gives its failures a ``CodeErrorDetail``.
"""

from dataclasses import dataclass, field
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from relay_core.user_code_sandbox.reply import CodeStackFrame


class _StoredStackFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    function_name: str | None
    line: int


class _StoredCodeError(BaseModel):
    """The JSON that is encrypted."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    what_failed: str
    message: str
    line: int | None
    stack: Annotated[list[_StoredStackFrame], Field(repr=False)]


@dataclass(frozen=True, slots=True)
class CodeErrorDetail:
    """An error of the user's code. For its owner only."""

    # In words for the owner. Can name a trade.
    what_failed: str = field(repr=False)
    # What the code threw, or what stopped it.
    message: str = field(repr=False)
    # The line of the user's code, when known.
    line: int | None
    # The calls in the user's code that led to it, the innermost one first.
    stack: tuple[CodeStackFrame, ...] = field(repr=False)

    def to_json(self) -> str:
        return _StoredCodeError(
            what_failed=self.what_failed, message=self.message, line=self.line,
            stack=[
                _StoredStackFrame(function_name=frame.function_name, line=frame.line)
                for frame in self.stack
            ],
        ).model_dump_json()


def code_error_detail_from_json(stored_json: str) -> CodeErrorDetail:
    """Raises ``ValidationError``, without what was stored, when it is not valid."""
    stored = _StoredCodeError.model_validate_json(stored_json)
    return CodeErrorDetail(
        what_failed=stored.what_failed, message=stored.message, line=stored.line,
        stack=tuple(
            CodeStackFrame(function_name=frame.function_name, line=frame.line)
            for frame in stored.stack
        ),
    )


@dataclass(frozen=True, slots=True)
class SavedCodeError:
    """The last error of a notifier's code, and when it came."""

    detail: CodeErrorDetail
    at: int
