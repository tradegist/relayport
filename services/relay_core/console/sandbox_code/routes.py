"""Console API — what a user needs to write code for the user code sandbox.

    GET  /sandbox-code/preview-trades  — the latest trades of the caller's relays, and the samples
    POST /sandbox-code/preview         — run unsaved code on them

Every route acts for the signed-in user only. A trade, the code, a cell and
an error text hold account data: no answer may be cached, and none of them is
ever logged.
"""

import asyncio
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
from relay_core.console.models import (
    PreviewLatestTrade,
    PreviewSampleTrade,
    PreviewTradesResponse,
    RelayPreviewTrades,
    SandboxCodePreviewRequest,
)
from relay_core.console.state import CONSOLE_STATE_KEY
from relay_core.user_code_sandbox.client import (
    SandboxError,
    UserCodeInput,
    UserCodeRequestError,
    check_code_can_be_sent,
)

from .code_runs import PREVIEW_NO_PLACE_TEXTS, refuse_without_a_place, sandbox_api_error
from .preview import load_latest_trades, run_preview
from .sample_trades import SAMPLE_TRADES

log = logging.getLogger("console.sandbox_code")

_SANDBOX_CODE_PATH = f"{CONSOLE_API_PREFIX}/sandbox-code"

MAX_PREVIEWS_PER_MINUTE = 20

# By owner.
_PREVIEW_LIMIT_KEY: web.AppKey[AttemptLimit] = web.AppKey("console_preview_limit")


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
    # From here to the start no await: a second preview sent at the same time
    # finds the place of the first one taken. A refused one is not counted.
    refuse_without_a_place(state.code_runs, owner_id, texts=PREVIEW_NO_PLACE_TEXTS)
    enforce_limit(
        request.app[_PREVIEW_LIMIT_KEY], owner_id, "Too many previews — try again in a minute",
    )
    try:
        response = await state.code_runs.start(
            owner_id, run_preview,
            owner_id, body.sandboxCode, state.relays_of(owner_id),
            None if body.relays is None else set(body.relays),
        )
    except SandboxError as exc:
        log.warning("Preview failed: %s", exc)
        raise sandbox_api_error(exc) from None
    return json_response(response)


def register_sandbox_code_routes(app: web.Application) -> None:
    """Register the endpoints and their limit on *app*."""
    app[_PREVIEW_LIMIT_KEY] = AttemptLimit(MAX_PREVIEWS_PER_MINUTE, 60)
    app.router.add_get(f"{_SANDBOX_CODE_PATH}/preview-trades", handle_get_preview_trades)
    app.router.add_post(f"{_SANDBOX_CODE_PATH}/preview", handle_preview)
