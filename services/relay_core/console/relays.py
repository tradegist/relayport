"""Console API — the signed-in user's relays.

    GET   /relays             — id, broker and name of each relay (for the notifier scope selector)
    PATCH /relays/{relay_id}  — whether the relay keeps its latest trades

What a relay is, is defined in env: only that setting can be changed here.
"""

import asyncio
import logging

from aiohttp import web

from relay_core.deliveries.latest_trades import OwnedLatestTrades
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

from .api import (
    CONSOLE_API_PREFIX,
    ApiError,
    enforce_limit,
    json_errors,
    json_response,
    no_store,
    parse_model,
    read_json,
)
from .auth.middleware import get_signed_in_owner_id
from .models import RelayListResponse, RelaySettings, RelaySettingsPatch, RelaySummary
from .state import CONSOLE_STATE_KEY

log = logging.getLogger("console.relays")

MAX_RELAY_CHANGES_PER_MINUTE = 20


@json_errors
async def handle_list_relays(request: web.Request) -> web.StreamResponse:
    """GET /relays — the signed-in user's running relays (for the scope selector)."""
    state = request.app[CONSOLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    return json_response(RelayListResponse(
        relays=[
            RelaySummary(id=relay.id, broker=relay.broker, name=relay.name)
            for relay in state.relays_of(owner_id).values()
        ],
    ))


def _set_keeps_latest_trade_sync(
    owner_id: OwnerId, relay_id: RelayId, keeps_latest_trade: bool,
) -> None:
    with connect_deliveries_db() as conn:
        OwnedLatestTrades(conn, owner_id).set_keeps_latest_trade(relay_id, keeps_latest_trade)


@no_store
@json_errors
async def handle_change_relay(request: web.Request) -> web.StreamResponse:
    """PATCH /relays/{relay_id} — turn the keeping of its latest trades on or off."""
    state = request.app[CONSOLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    relay = state.relays_of(owner_id).get(RelayId(request.match_info["relay_id"]))
    if relay is None:
        raise ApiError(404, "Relay not found")
    body = parse_model(RelaySettingsPatch, await read_json(request))
    enforce_limit(
        state.relay_change_limit, owner_id, "Too many changes — try again in a minute",
    )
    await asyncio.to_thread(
        _set_keeps_latest_trade_sync, owner_id, relay.id, body.keepsLatestTrade,
    )
    log.info(
        "[%s] The latest trades are %s", relay.id,
        "kept from now on" if body.keepsLatestTrade else "no longer kept, and were deleted",
    )
    return json_response(RelaySettings(id=relay.id, keepsLatestTrade=body.keepsLatestTrade))


def register_relay_routes(router: web.UrlDispatcher) -> None:
    router.add_get(f"{CONSOLE_API_PREFIX}/relays", handle_list_relays)
    router.add_patch(f"{CONSOLE_API_PREFIX}/relays/{{relay_id}}", handle_change_relay)
