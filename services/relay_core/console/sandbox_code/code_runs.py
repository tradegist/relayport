"""Running a user's code on their request: a preview, or the check of a save.

Both share one queue, so that neither takes more of the container than it has.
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

# As many as the container takes: one that runs and four that wait. Each
# spends its time waiting for the container, so it needs a thread.
MAX_CONCURRENT_CODE_RUNS = 5

_BUSY_RETRY_AFTER_S = 10


def build_code_run_queue() -> CallQueue:
    return CallQueue(
        max_concurrent=MAX_CONCURRENT_CODE_RUNS, max_waiting=0, max_per_owner=1,
        thread_name_prefix="preview",
    )


@dataclass(frozen=True)
class NoPlaceTexts:
    """What a user reads when a run of their code finds no place."""

    owner_has_a_run: str
    every_place_is_taken: str


PREVIEW_NO_PLACE_TEXTS = NoPlaceTexts(
    owner_has_a_run="Your previous preview is still running",
    every_place_is_taken=(
        "Too many previews are running at the moment. Try again in a few seconds"
    ),
)

# The place of the user can be taken by a preview or by another save.
_CODE_CHECK_NO_PLACE_TEXTS = NoPlaceTexts(
    owner_has_a_run=(
        "The code could not be checked: another run of your code is still going on. "
        "Try again in a few seconds"
    ),
    every_place_is_taken=(
        "The code could not be checked: too many runs of code are going on at the "
        "moment. Try again in a few seconds"
    ),
)


def refuse_without_a_place(
    code_runs: CallQueue, owner_id: OwnerId, *, texts: NoPlaceTexts,
) -> None:
    """Raises ``ApiError`` with one of *texts* when a run of *owner_id* would find no place."""
    try:
        code_runs.refuse_if_full(owner_id)
    except OwnerCallLimitError:
        raise ApiError(429, texts.owner_has_a_run) from None
    except CallQueueFullError:
        log.warning("Run of a user's code refused: too many in progress")
        raise ApiError(
            503, texts.every_place_is_taken,
            headers={"Retry-After": str(_BUSY_RETRY_AFTER_S)},
        ) from None


def sandbox_api_error(exc: SandboxError) -> ApiError:
    """The answer when the container gave no usable one. Not the code's fault."""
    if isinstance(exc, SandboxUnreachableError):
        return ApiError(503, "The sandbox that runs the code is not running on this RelayPort")
    if isinstance(exc, SandboxBusyError):
        return ApiError(
            503, "The sandbox is busy with other code. Try again in a few seconds",
            headers={"Retry-After": str(_BUSY_RETRY_AFTER_S)},
        )
    if isinstance(exc, SandboxTooSlowError):
        return ApiError(504, "The sandbox did not answer in time. Try again")
    return ApiError(502, "The sandbox did not answer as expected. Try again later")


async def reject_code_that_does_not_parse(
    code_runs: CallQueue, owner_id: OwnerId, sandbox_code: str, *, field: str,
) -> None:
    """Have the sandbox parse *sandbox_code*. It is not run: there is no trade.

    Raises:
        ApiError: 400 with an error on *field* when it does not parse. Another
            status when there is no place for the check, or when the sandbox
            could not tell.
    """
    # No await in between: the place that was found is the one taken.
    refuse_without_a_place(code_runs, owner_id, texts=_CODE_CHECK_NO_PLACE_TEXTS)
    try:
        await code_runs.start(owner_id, run_user_code, sandbox_code, [], kind="preview")
    except UserCodeError as exc:
        where = "" if exc.line is None else f"Line {exc.line}: "
        raise ApiError(400, "Invalid request", fields={field: f"{where}{exc}"}) from None
    except SandboxError as exc:
        log.warning("Code could not be checked: %s", exc)
        raise sandbox_api_error(exc) from None
