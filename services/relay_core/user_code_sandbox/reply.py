"""What the relay accepts as a reply from the user code sandbox.

The container runs hostile code, so its reply is read as if that code had
written it: a strict model, a limited size, and no value that JSON or Python
would let through and a later step would choke on.
"""

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from relay_core.user_code_sandbox.limits import (
    MAX_CELL_CHARACTERS,
    MAX_CELLS,
    MAX_ERROR_CHARACTERS,
    MAX_FUNCTION_NAME_CHARACTERS,
    MAX_ROW_CHARACTERS,
    MAX_STACK_FRAMES,
    MAX_TRADES,
)

# ``check`` only asks whether the code parses, and is sent without a trade. The
# container gives it its turn before the previews.
RunKind = Literal["delivery", "check", "preview"]

_Text = Annotated[str, Field(max_length=MAX_CELL_CHARACTERS)]
_Number = Annotated[float, Field(allow_inf_nan=False)]
Cell = _Text | _Number | bool | None


@dataclass(frozen=True)
class SheetRow:
    """The cells the code returned for one trade."""

    cells: list[Cell]


@dataclass(frozen=True)
class CodeStackFrame:
    """One call in the user's code. The name is the user's: never for the logs."""

    # None for a function without a name, and for the code itself.
    function_name: str | None
    line: int


@dataclass(frozen=True)
class SheetRowError:
    """Why the code gave no row for one trade. For the user, never for the logs."""

    message: str
    # The line of the user's code, when known.
    line: int | None
    # The calls in the user's code that led to it, the innermost one first.
    # Empty when they are not known.
    stack: tuple[CodeStackFrame, ...] = ()


class InvalidReplyError(Exception):
    """The container's reply is not one the relay accepts."""


# How the user's code failed as a whole.
UserCodeFailure = Literal["syntax_error", "timed_out", "crashed"]


class UserCodeError(Exception):
    """The user's code failed as a whole: no trade has a result.

    The message comes from the user's code and can contain trade data. It is
    for the user, never for the logs. ``failure`` is the container's own word
    for what happened, and safe anywhere.
    """

    def __init__(self, message: str, line: int | None, failure: UserCodeFailure) -> None:
        super().__init__(message)
        self.line = line
        self.failure = failure


# The codes of a reply that say the container did not run the code.
RefusalCode = Literal["invalid_request", "not_started", "busy"]


class SandboxRefusedError(Exception):
    """The container did not run the code. The user's code is not the cause.

    The message is the code of the refusal and nothing else: the text the
    container sent with it is not a ``RefusalCode``, so mypy refuses it here.
    """

    def __init__(self, code: RefusalCode) -> None:
        super().__init__(code)
        self.code = code


class _ReplyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


_Line = Annotated[int, Field(ge=1, le=100_000)]


class _StackFrame(_ReplyModel):
    functionName: str | None
    line: _Line


class _CodeError(_ReplyModel):
    message: str
    line: _Line | None
    stack: Annotated[list[_StackFrame], Field(max_length=MAX_STACK_FRAMES)]


class _RowResult(_ReplyModel):
    cells: Annotated[list[Cell], Field(min_length=1, max_length=MAX_CELLS)]

    @model_validator(mode="after")
    def _limit_row_length(self) -> Self:
        if sum(len(cell) for cell in self.cells if isinstance(cell, str)) > MAX_ROW_CHARACTERS:
            raise ValueError("the row is too long")
        return self


class _ErrorResult(_ReplyModel):
    error: _CodeError


class _RunError(_ReplyModel):
    code: Literal[
        "invalid_request", "syntax_error", "timed_out", "crashed", "not_started", "busy",
    ]
    message: str
    line: _Line | None


class _Reply(_ReplyModel):
    results: Annotated[
        list[_RowResult | _ErrorResult], Field(max_length=MAX_TRADES),
    ] | None = None
    error: _RunError | None = None


# The supervisor writes at most seven digits (``MAX_WAITED_MS`` in its source).
_WAITED_MS_PREFIX = re.compile(rb"(0|[1-9][0-9]{0,6}) ")


def split_waited_ms(line: bytes) -> tuple[int, bytes]:
    """Split a reply line into the time the request waited for its turn and the rest.

    The container's supervisor writes the number, in front of what the run
    answered. The rest is still to be read by ``parse_reply``.

    Raises:
        InvalidReplyError: When the line does not start with that number.
    """
    prefix = _WAITED_MS_PREFIX.match(line)
    if prefix is None:
        raise InvalidReplyError("The reply does not start with the time it waited")
    return int(prefix.group(1)), line[prefix.end():]


def parse_reply(
    line: bytes, *, kind: RunKind, trade_count: int,
) -> list[SheetRow | SheetRowError]:
    """Return the result of each trade, in order, from a reply without its waiting time.

    A delivery stops at its first failed trade: only its last result can be a
    ``SheetRowError``, and the trades after it have none. A preview goes on.

    Raises:
        UserCodeError: When the user's code failed as a whole.
        SandboxRefusedError: When the container did not run the code.
        InvalidReplyError: When the reply is not acceptable.
    """
    try:
        # Read by Pydantic itself: it limits the nesting, refuses invalid
        # Unicode and builds no object that the model does not describe.
        reply = _Reply.model_validate_json(line)
    except ValidationError as exc:
        # Not the values, nor their place: a hostile reply chooses both.
        raise InvalidReplyError(
            f"The reply has {exc.error_count()} invalid field(s)"
        ) from None
    if (reply.error is None) == (reply.results is None):
        raise InvalidReplyError("The reply must have either results or an error")
    _refuse_repeated_keys(line)
    if reply.error is not None:
        if reply.error.code in ("invalid_request", "not_started", "busy"):
            # Its code only, which this test narrows to a `RefusalCode`. The text
            # beside it is the container's, and this error ends up in a message
            # that must hold nothing of the user's.
            raise SandboxRefusedError(reply.error.code)
        if reply.error.code in ("syntax_error", "timed_out", "crashed"):
            raise UserCodeError(
                clean_error_text(reply.error.message), reply.error.line, reply.error.code,
            )
        raise InvalidReplyError("The reply has an error without a known code")

    results: list[SheetRow | SheetRowError] = [
        SheetRow(result.cells) if isinstance(result, _RowResult)
        else _to_row_error(result.error)
        for result in reply.results or []
    ]
    has_every_result = len(results) == trade_count
    stopped_at_error = (
        kind == "delivery"
        and 0 < len(results) < trade_count
        and isinstance(results[-1], SheetRowError)
    )
    if not has_every_result and not stopped_at_error:
        raise InvalidReplyError(f"The reply has {len(results)} result(s) for {trade_count} trade(s)")
    if kind == "delivery" and any(isinstance(result, SheetRowError) for result in results[:-1]):
        raise InvalidReplyError("The reply of a delivery has a result after a failed trade")
    return results


class _RepeatedKeyError(Exception):
    pass


def _refuse_pairs_with_a_repeated_key(pairs: list[tuple[str, object]]) -> None:
    if len({key for key, _ in pairs}) != len(pairs):
        raise _RepeatedKeyError


def _refuse_repeated_keys(line: bytes) -> None:
    """Raise ``InvalidReplyError`` when an object of *line* gives a key twice.

    Pydantic keeps the last of them. The container's supervisor tells by how
    the answer of a run starts whether a run may give it: a second ``error``
    behind the first one would pass as a refusal of the container itself. For
    a line that Pydantic accepted: nothing is built from it here.
    """
    try:
        json.loads(line, object_pairs_hook=_refuse_pairs_with_a_repeated_key)
    except _RepeatedKeyError:
        raise InvalidReplyError("The reply gives a key twice") from None
    except (ValueError, RecursionError):
        raise InvalidReplyError("The reply cannot be read a second time") from None


def _to_row_error(error: _CodeError) -> SheetRowError:
    return SheetRowError(
        clean_error_text(error.message),
        error.line,
        tuple(
            CodeStackFrame(
                function_name=clean_error_text(
                    frame.functionName or "", max_characters=MAX_FUNCTION_NAME_CHARACTERS,
                ) or None,
                line=frame.line,
            )
            for frame in error.stack
        ),
    )


def clean_error_text(text: str, *, max_characters: int = MAX_ERROR_CHARACTERS) -> str:
    """One short line of *text* without characters that control a terminal or a display."""
    # Cut first: the text can be as long as the whole reply.
    printable = "".join(
        " " if character.isspace()
        # Cc: control characters. Cf: invisible ones, which can also reverse the text.
        else "" if unicodedata.category(character) in ("Cc", "Cf")
        else character
        for character in text[:max_characters]
    )
    return " ".join(printable.split())
