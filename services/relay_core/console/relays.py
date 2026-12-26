"""Console API — the relays this instance runs.

    GET /relays — id, broker and name of each relay (for the notifier scope selector)
"""

from aiohttp import web

from .api import CONSOLE_API_PREFIX, json_errors, json_response
from .models import RelayListResponse, RelaySummary
from .state import CONSOLE_STATE_KEY


@json_errors
async def handle_list_relays(request: web.Request) -> web.StreamResponse:
    """GET /relays — the relays this instance runs (for the scope selector)."""
    state = request.app[CONSOLE_STATE_KEY]
    return json_response(RelayListResponse(
        relays=[
            RelaySummary(id=relay.id, broker=relay.broker, name=relay.name)
            for relay in state.relays.values()
        ],
    ))


def register_relay_routes(router: web.UrlDispatcher) -> None:
    router.add_get(f"{CONSOLE_API_PREFIX}/relays", handle_list_relays)
