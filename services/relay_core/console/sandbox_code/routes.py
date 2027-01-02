"""Console API — what a user needs to write code for the user code sandbox.

    GET  /sandbox-code/preview-trades  — the latest trades of the caller's relays, and the samples
    POST /sandbox-code/preview         — run unsaved code on them

Every route acts for the signed-in user only. A trade, the code, a cell and
an error text hold account data: no answer may be cached, and none of them is
ever logged.
"""

import asyncio
import contextlib
import logging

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
from relay_core.console.call_queue import CallQueueFullError
from relay_core.console.models import (
    PreviewLatestTrade,
    PreviewSampleTrade,
    PreviewTradesResponse,
    RelayPreviewTrades,
    SandboxCodePreviewRequest,
    SandboxCodePreviewResponse,
)
from relay_core.console.state import CONSOLE_STATE_KEY, ConsoleState
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.client import (
    SandboxError,
    UserCodeInput,
    UserCodeRequestError,
    check_code_can_be_sent,
)

from .code_runs import BUSY_RETRY_AFTER_S, sandbox_api_error
from .preview import load_latest_trades, run_preview
from .preview_turns import (
    OwnerHasAPreviewError,
    PreviewTurnNotTakenError,
    PreviewTurns,
    TooManyPreviewsWaitError,
)
from .sample_trades import SAMPLE_TRADES

log = logging.getLogger("console.sandbox_code")

_SANDBOX_CODE_PATH = f"{CONSOLE_API_PREFIX}/sandbox-code"

MAX_PREVIEWS_PER_MINUTE = 20
# How long a preview waits for its turn. The preview of another user lasts up to
# 10 seconds, and a little more until it is killed.
PREVIEW_TURN_WAIT_S = 12.0
# Owners whose preview waits for its turn. A wait holds a request and no thread.
MAX_WAITING_PREVIEWS = 50

# By owner.
_PREVIEW_LIMIT_KEY: web.AppKey[AttemptLimit] = web.AppKey("console_preview_limit")
PREVIEW_TURNS_KEY: web.AppKey[PreviewTurns] = web.AppKey("console_preview_turns")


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
                    PreviewLatestTrade(
                        isMadeUp=latest.is_made_up,
                        context=UserCodeInput(
                            trade=latest.trade, broker=relay.broker, relay_id=relay.id,
                        ).to_context(),
                    )
                    for latest in stored.latest_trades if latest.relay_id == relay.id
                ],
            )
            for relay in relays.values()
        ],
        samples=[
            PreviewSampleTrade(
                name=sample.name, context=sample.user_code_input.to_context(),
            )
            for sample in SAMPLE_TRADES
        ],
    ))


@no_store
@json_errors
async def handle_preview(request: web.Request) -> web.StreamResponse:
    """POST /sandbox-code/preview — run unsaved code on the samples and latest trades."""
    state = request.app[CONSOLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    body = parse_model(SandboxCodePreviewRequest, await read_json(request))
    try:
        check_code_can_be_sent(body.sandboxCode)
    except UserCodeRequestError as exc:
        raise ApiError(400, "Invalid request", fields={"sandboxCode": str(exc)}) from None
    turns = request.app[PREVIEW_TURNS_KEY]
    # From here to the wait for the turn no await: a second preview sent at the
    # same time finds the first one there. A refused one is not counted.
    _refuse_without_a_place_to_wait(turns, owner_id)
    enforce_limit(
        request.app[_PREVIEW_LIMIT_KEY], owner_id, "Too many previews — try again in a minute",
    )
    try:
        await turns.take_turn(owner_id, wait_limit_s=PREVIEW_TURN_WAIT_S)
    except PreviewTurnNotTakenError:
        raise _too_many_previews_are_running() from None
    try:
        response = await _start_preview_and_give_the_turn_back(
            state, turns, owner_id, body.sandboxCode,
            None if body.relays is None else set(body.relays),
        )
    except SandboxError as exc:
        log.warning("Preview failed: %s", exc)
        raise sandbox_api_error(exc) from None
    return json_response(response)


def _too_many_previews_are_running() -> ApiError:
    return ApiError(
        503, "Too many previews are running at the moment. Try again in a few seconds",
        headers={"Retry-After": str(BUSY_RETRY_AFTER_S)},
    )


def _refuse_without_a_place_to_wait(turns: PreviewTurns, owner_id: OwnerId) -> None:
    """Raises ``ApiError`` when a preview of *owner_id* could neither run nor wait."""
    try:
        turns.refuse_without_a_place(owner_id)
    except OwnerHasAPreviewError:
        raise ApiError(429, "Your previous preview is still running") from None
    except TooManyPreviewsWaitError:
        log.warning("Preview refused: %d already wait for their turn", turns.waiting_count)
        raise _too_many_previews_are_running() from None


def _start_preview_and_give_the_turn_back(
    state: ConsoleState,
    turns: PreviewTurns,
    owner_id: OwnerId,
    sandbox_code: str,
    chosen_relay_ids: set[RelayId] | None,
) -> asyncio.Future[SandboxCodePreviewResponse]:
    """Start the preview of the owner who holds the turn.

    The turn is given back by the thread of the run, when the run has really
    ended: a request that is cancelled leaves its run going on, and the next
    preview would wait behind it in the container.
    """
    loop = asyncio.get_running_loop()
    relays = state.relays_of(owner_id)

    def run_then_give_the_turn_back() -> SandboxCodePreviewResponse:
        try:
            return run_preview(owner_id, sandbox_code, relays, chosen_relay_ids)
        finally:
            # A closed loop is a relay that stops: nobody waits for a turn.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(turns.give_back, owner_id)

    try:
        # Shielded: a run that is cancelled before its thread takes it never
        # starts, and would never give the turn back.
        return asyncio.shield(state.previews.start(owner_id, run_then_give_the_turn_back))
    except CallQueueFullError:
        # The thread of the previews is still busy with a run that nobody holds a turn for.
        turns.give_back(owner_id)
        log.warning("Preview refused: the thread of the previews is busy")
        raise _too_many_previews_are_running() from None


def register_sandbox_code_routes(app: web.Application) -> None:
    """Register the endpoints and their limit on *app*."""
    app[_PREVIEW_LIMIT_KEY] = AttemptLimit(MAX_PREVIEWS_PER_MINUTE, 60)
    app[PREVIEW_TURNS_KEY] = PreviewTurns(max_waiting=MAX_WAITING_PREVIEWS)
    app.router.add_get(f"{_SANDBOX_CODE_PATH}/preview-trades", handle_get_preview_trades)
    app.router.add_post(f"{_SANDBOX_CODE_PATH}/preview", handle_preview)
