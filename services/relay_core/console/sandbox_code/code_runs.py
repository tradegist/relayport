"""Running a user's code on their request: a preview, or the check of a save.

Each has threads of its own. A preview can last as long as the container lets
code run, and the check of a save is over in a moment: previews must not take
the places of the checks, or a user could not save the repair of code that
fails while others preview.
"""

import logging
from dataclasses import dataclass

from relay_core.owner_id import OwnerId
from relay_core.user_code_sandbox.client import (
    SandboxBusyError,
    SandboxError,
    SandboxTooSlowError,
    SandboxUnreachableError,
    run_user_code,
)
from relay_core.user_code_sandbox.reply import UserCodeError

from ..api import ApiError
from ..call_queue import CallQueue, CallQueueFullError, OwnerCallLimitError

log = logging.getLogger("console.sandbox_code")

# One preview at a time is sent to the container (``preview_turns``), and its
# thread is busy until the run has really ended.
MAX_CONCURRENT_PREVIEWS = 1
# As many checks as the container takes: one that runs and four that wait. Each
# spends its time waiting for the container, so it needs a thread.
MAX_CONCURRENT_CODE_CHECKS = 5

BUSY_RETRY_AFTER_S = 10


def build_preview_queue() -> CallQueue:
    # ``PreviewTurns`` lets one preview run at a time, and one per owner. Its run
    # gives the turn back a moment before its place here is free, so the next
    # preview, of another owner or of the same one, needs a second place.
    return CallQueue(
        max_concurrent=MAX_CONCURRENT_PREVIEWS, max_waiting=1, max_per_owner=2,
        thread_name_prefix="preview",
    )


def build_code_check_queue() -> CallQueue:
    return CallQueue(
        max_concurrent=MAX_CONCURRENT_CODE_CHECKS, max_waiting=0, max_per_owner=1,
        thread_name_prefix="code-check",
    )


@dataclass(frozen=True)
class NoPlaceTexts:
    """What a user reads when a run of their code finds no place."""

    owner_has_a_run: str
    every_place_is_taken: str


_CODE_CHECK_NO_PLACE_TEXTS = NoPlaceTexts(
    owner_has_a_run=(
        "The code could not be checked: another check of your code is still going on. "
        "Try again in a few seconds"
    ),
    every_place_is_taken=(
        "The code could not be checked: too many checks of code are going on at the "
        "moment. Try again in a few seconds"
    ),
)


def refuse_without_a_place(
    code_checks: CallQueue, owner_id: OwnerId, *, texts: NoPlaceTexts,
) -> None:
    """Raises ``ApiError`` with one of *texts* when a check for *owner_id* would find no place."""
    try:
        code_checks.refuse_if_full(owner_id)
    except OwnerCallLimitError:
        raise ApiError(429, texts.owner_has_a_run) from None
    except CallQueueFullError:
        log.warning("Check of a user's code refused: too many in progress")
        raise ApiError(
            503, texts.every_place_is_taken,
            headers={"Retry-After": str(BUSY_RETRY_AFTER_S)},
        ) from None


def sandbox_api_error(exc: SandboxError) -> ApiError:
    """The answer when the container gave no usable one. Not the code's fault."""
    if isinstance(exc, SandboxUnreachableError):
        return ApiError(503, "The sandbox that runs the code is not running on this RelayPort")
    if isinstance(exc, SandboxBusyError):
        return ApiError(
            503, "The sandbox is busy at the moment. Try again in a few seconds",
            headers={"Retry-After": str(BUSY_RETRY_AFTER_S)},
        )
    if isinstance(exc, SandboxTooSlowError):
        return ApiError(504, "The sandbox did not answer in time. Try again")
    return ApiError(502, "The sandbox did not answer as expected. Try again later")


async def reject_code_that_does_not_parse(
    code_checks: CallQueue, owner_id: OwnerId, sandbox_code: str, *, field: str,
) -> None:
    """Have the sandbox parse *sandbox_code*. It is not run: there is no trade.

    Sent as a ``check``, which the container answers before the previews that
    wait.

    Raises:
        ApiError: 400 with an error on *field* when it does not parse. Another
            status when there is no place for the check, or when the sandbox
            could not tell.
    """
    # No await in between: the place that was found is the one taken.
    refuse_without_a_place(code_checks, owner_id, texts=_CODE_CHECK_NO_PLACE_TEXTS)
    try:
        await code_checks.start(owner_id, run_user_code, sandbox_code, [], kind="check")
    except UserCodeError as exc:
        where = "" if exc.line is None else f"Line {exc.line}: "
        raise ApiError(400, "Invalid request", fields={field: f"{where}{exc}"}) from None
    except SandboxError as exc:
        log.warning("Code could not be checked: %s", exc)
        raise sandbox_api_error(exc) from None
