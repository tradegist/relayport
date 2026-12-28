"""Console API — what a user needs to write code for the user code sandbox.

    GET  /sandbox-code/preview-trades  — the latest trades of the caller's relays, and the samples
    POST /sandbox-code/preview         — run unsaved code on them

Every route acts for the signed-in user only. A trade, the code, a cell and
an error text hold account data: no answer may be cached, and none of them is
ever logged.
"""

import asyncio
import logging
from dataclasses import dataclass

from aiohttp import web

from relay_core.console.api import (
    CONSOLE_API_PREFIX,
    ApiError,
    enforce_limit,
    json_errors,
    json_response,
    no_store,
    parse_model,
    read_json,
)
from relay_core.console.attempt_limit import AttemptLimit
from relay_core.console.auth.middleware import get_signed_in_owner_id
from relay_core.console.call_queue import CallQueue, CallQueueFullError, OwnerCallLimitError
from relay_core.console.models import (
    PreviewLatestTrade,
    PreviewSampleTrade,
    PreviewTradesResponse,
    RelayPreviewTrades,
    SandboxCodePreviewRequest,
)
from relay_core.console.state import CONSOLE_STATE_KEY
from relay_core.owner_id import OwnerId
from relay_core.user_code_sandbox.client import (
    SandboxBusyError,
    SandboxError,
    SandboxTooSlowError,
    SandboxUnreachableError,
    UserCodeRequestError,
    check_code_can_be_sent,
)

from .preview import load_latest_trades, run_preview
from .sample_trades import SAMPLE_TRADES

log = logging.getLogger("console.sandbox_code")

_SANDBOX_CODE_PATH = f"{CONSOLE_API_PREFIX}/sandbox-code"

MAX_PREVIEWS_PER_MINUTE = 20

# As many as the container takes: one that runs and four that wait. Each
# spends its time waiting for the container, so it needs a thread.
MAX_CONCURRENT_PREVIEWS = 5

_BUSY_RETRY_AFTER_S = 10


@dataclass(frozen=True, slots=True)
class _SandboxCodeState:
    """What the handlers below share, for one application."""

    previews: CallQueue
    # By owner.
    preview_limit: AttemptLimit


_STATE_KEY: web.AppKey[_SandboxCodeState] = web.AppKey("console_sandbox_code")


@no_store
@json_errors
async def handle_get_preview_trades(request: web.Request) -> web.StreamResponse:
    """GET /sandbox-code/preview-trades — what a preview runs the code on."""
    owner_id = get_signed_in_owner_id(request)
    relays = request.app[CONSOLE_STATE_KEY].relays_of(owner_id)
    stored = await asyncio.to_thread(load_latest_trades, owner_id)
    return json_response(PreviewTradesResponse(
        relays=[
            RelayPreviewTrades(
                relayId=relay.id,
                broker=relay.broker,
                keepsLatestTrade=relay.id not in stored.relays_keeping_none,
                latestTrades=[
                    PreviewLatestTrade(isMadeUp=latest.is_made_up, trade=latest.trade)
                    for latest in stored.latest_trades if latest.relay_id == relay.id
                ],
            )
            for relay in relays.values()
        ],
        samples=[
            PreviewSampleTrade(
                name=sample.name,
                broker=sample.user_code_input.broker,
                relayId=sample.user_code_input.relay_id,
                trade=sample.user_code_input.trade,
            )
            for sample in SAMPLE_TRADES
        ],
    ))


def _refuse_without_a_place(previews: CallQueue, owner_id: OwnerId) -> None:
    try:
        previews.refuse_if_full(owner_id)
    except OwnerCallLimitError:
        raise ApiError(429, "Your previous preview is still running") from None
    except CallQueueFullError:
        log.warning("Preview refused: too many previews in progress")
        raise ApiError(
            503, "Too many previews are running at the moment. Try again in a few seconds",
            headers={"Retry-After": str(_BUSY_RETRY_AFTER_S)},
        ) from None


def _to_api_error(exc: SandboxError) -> ApiError:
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


@no_store
@json_errors
async def handle_preview(request: web.Request) -> web.StreamResponse:
    """POST /sandbox-code/preview — run unsaved code on the samples and latest trades."""
    state = request.app[_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    body = parse_model(SandboxCodePreviewRequest, await read_json(request))
    try:
        check_code_can_be_sent(body.sandboxCode)
    except UserCodeRequestError as exc:
        raise ApiError(400, "Invalid request", fields={"sandboxCode": str(exc)}) from None
    # From here to the start no await: a second preview sent at the same time
    # finds the place of the first one taken. A refused one is not counted.
    _refuse_without_a_place(state.previews, owner_id)
    enforce_limit(state.preview_limit, owner_id, "Too many previews — try again in a minute")
    try:
        response = await state.previews.start(
            owner_id, run_preview,
            owner_id, body.sandboxCode, request.app[CONSOLE_STATE_KEY].relays_of(owner_id),
            None if body.relays is None else set(body.relays),
        )
    except SandboxError as exc:
        log.warning("Preview failed: %s", exc)
        raise _to_api_error(exc) from None
    return json_response(response)


def register_sandbox_code_routes(app: web.Application) -> None:
    """Register the endpoints and what they share on *app*."""
    previews = CallQueue(
        max_concurrent=MAX_CONCURRENT_PREVIEWS, max_waiting=0, max_per_owner=1,
        thread_name_prefix="preview",
    )
    app[_STATE_KEY] = _SandboxCodeState(
        previews=previews, preview_limit=AttemptLimit(MAX_PREVIEWS_PER_MINUTE, 60),
    )

    async def close_previews(_: web.Application) -> None:
        previews.close()

    app.on_cleanup.append(close_previews)
    app.router.add_get(f"{_SANDBOX_CODE_PATH}/preview-trades", handle_get_preview_trades)
    app.router.add_post(f"{_SANDBOX_CODE_PATH}/preview", handle_preview)
