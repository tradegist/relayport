"""The last error of a notifier's code, as the trade queue keeps it for its owner.

One per notifier, so that its owner can see why a trade was not written. It
names a trade, and its message can quote anything the code read, so it is stored
encrypted and never logged or emailed. No type of notifier is named here: each
one that runs its owner's code gives its failures a ``CodeErrorDetail``, made
by ``build_code_error``.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from relay_core.user_code_sandbox.reply import CodeStackFrame


class _StoredStackFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    function_name: str | None
    line: int


class _StoredCodeLine(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    line: int
    text: str


class _StoredCodeError(BaseModel):
    """The JSON that is encrypted."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    what_failed: str
    message: str
    line: int | None
    stack: Annotated[list[_StoredStackFrame], Field(repr=False)]
    # An error can be stored without them: it is then shown without its lines.
    code_lines: Annotated[list[_StoredCodeLine], Field(default_factory=list, repr=False)]


@dataclass(frozen=True, slots=True)
class CodeLine:
    """A line of the code that ran, so that it can be told whether it changed since."""

    line: int
    text: str = field(repr=False)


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
    # The lines that ``line`` and ``stack`` name, each once, in the order of the code.
    code_lines: tuple[CodeLine, ...] = field(repr=False)

    def to_json(self) -> str:
        return _StoredCodeError(
            what_failed=self.what_failed, message=self.message, line=self.line,
            stack=[
                _StoredStackFrame(function_name=frame.function_name, line=frame.line)
                for frame in self.stack
            ],
            code_lines=[
                _StoredCodeLine(line=code_line.line, text=code_line.text)
                for code_line in self.code_lines
            ],
        ).model_dump_json()


def build_code_error(
    code: str,
    *,
    what_failed: str,
    message: str,
    line: int | None,
    stack: Sequence[CodeStackFrame] = (),
) -> CodeErrorDetail:
    """Describe an error of *code*, with the lines of it that the error names.

    Their text is taken from *code*, never from the sandbox's reply. A line
    that *code* does not have is left out.
    """
    # Counted as the sandbox counts them.
    lines = code.split("\n")
    named = {frame.line for frame in stack} | ({line} if line is not None else set())
    return CodeErrorDetail(
        what_failed=what_failed, message=message, line=line, stack=tuple(stack),
        code_lines=tuple(
            CodeLine(number, lines[number - 1].removesuffix("\r"))
            for number in sorted(named) if 1 <= number <= len(lines)
        ),
    )


def code_error_detail_from_json(stored_json: str) -> CodeErrorDetail:
    """Raises ``ValidationError``, without what was stored, when it is not valid."""
    stored = _StoredCodeError.model_validate_json(stored_json)
    return CodeErrorDetail(
        what_failed=stored.what_failed, message=stored.message, line=stored.line,
        stack=tuple(
            CodeStackFrame(function_name=frame.function_name, line=frame.line)
            for frame in stored.stack
        ),
        code_lines=tuple(
            CodeLine(code_line.line, code_line.text) for code_line in stored.code_lines
        ),
    )


@dataclass(frozen=True, slots=True)
class SavedCodeError:
    """The last error of a notifier's code, and when it came."""

    detail: CodeErrorDetail
    at: int
