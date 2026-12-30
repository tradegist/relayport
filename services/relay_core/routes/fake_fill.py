"""Fake fill route — development only.

    POST /relays/{relay_id}/fake-fill   — authenticated (Bearer API_TOKEN)

Sends made-up fills through the listener's real dispatch path (dedup, notify,
delivery recording, mark), so a developer can watch how notifiers behave
without a broker producing a trade. One by default; with ``count``, that many
trades in one payload.

The route is registered on the local stack, where the fill goes to the
notifiers' own destinations, and on any stack while ``DEBUG_WEBHOOK_PATH``
sends every notifier to the debug inbox instead. On a normal deployment it
does not exist (``relay_core.made_up_fills`` holds the rule).
"""

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from shared import BuySell, Fill, RelayName, Source

from .. import BrokerRelay
from ..deliveries.recorder import RetryNotQueuedError
from ..deliveries.trade_queue.queueing import TradesNotQueuedError
from ..listener_engine import send_made_up_fills_and_mark
from ..notifier import NotificationError
from ..notifier.debug_inbox import debug_webhook_url
from ..relay_id import RelayId
from .middlewares import AUTH_PREFIX

log = logging.getLogger("routes.fake_fill")

FAKE_FILL_PATH = f"{AUTH_PREFIX}/{{relay_id}}/fake-fill"

_RELAYS_KEY: web.AppKey[dict[RelayId, BrokerRelay]] = web.AppKey("fake_fill_relays")

# The canonical fill timestamp: naive, UTC (see shared.time_format).
_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S"

# What a real-time fill of each relay reports as its source. Looked up with
# a KeyError-free guard below, so a relay added to RelayName without an entry
# here fails the request with a clear message instead of guessing.
_REAL_TIME_SOURCE: dict[RelayName, Source] = {
    "ibkr": "commissionReportEvent",
    "kraken": "ws_execution",
}

MAX_FAKE_FILLS = 100

_Identifier = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64),
]
_Symbol = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32),
]


class FakeFillRequest(BaseModel):
    """Body of ``POST /relays/{relay}/fake-fill``. Not part of the public contract."""

    model_config = ConfigDict(extra="forbid")

    side: BuySell
    symbol: _Symbol = "FAKE"
    volume: float = Field(default=1.0, gt=0)
    price: float = Field(default=100.0, gt=0)
    # Omit both for a new trade each time. Repeat an execId to send the same
    # fill again: it is dropped by dedup once it has been marked processed.
    # With a count above 1, each trade gets its number at the end of both.
    execId: _Identifier | None = None
    orderId: _Identifier | None = None
    # How many trades, of one fill each, in one payload.
    count: int = Field(default=1, ge=1, le=MAX_FAKE_FILLS)


def _number_suffix(request: FakeFillRequest, number: int) -> str:
    """What tells the ids of trade *number* from the others: nothing for a single trade."""
    return "" if request.count == 1 else f"-{number}"


def build_fake_fills(broker: RelayName, request: FakeFillRequest) -> list[Fill]:
    """Build the fills a fake-fill request describes, a second apart, the last one now.

    Unsigned magnitudes are passed for volume and cost: the ``Fill`` model
    signs them from ``side``, as it does for every adapter.

    Raises:
        RuntimeError: When the broker has no entry in ``_REAL_TIME_SOURCE``.
    """
    source = _REAL_TIME_SOURCE.get(broker)
    if source is None:
        raise RuntimeError(f"No fake-fill source is defined for broker {broker!r}")
    now = datetime.now(UTC)
    return [
        Fill(
            execId=f"{request.execId}{_number_suffix(request, number)}",
            orderId=f"{request.orderId}{_number_suffix(request, number)}",
            symbol=request.symbol,
            assetClass="equity",
            side=request.side,
            orderType="market",
            price=request.price,
            volume=request.volume,
            cost=request.price * request.volume,
            fee=0.0,
            timestamp=(now - timedelta(seconds=request.count - number)).strftime(
                _TIMESTAMP_FORMAT,
            ),
            source=source,
            currency="USD",
            raw={"fakeFill": True},
        )
        for number in range(1, request.count + 1)
    ]


def with_ids(request: FakeFillRequest) -> FakeFillRequest:
    """*request* with a new id for each one it leaves out."""
    suffix = uuid.uuid4().hex[:12]
    return request.model_copy(update={
        "execId": request.execId or f"FAKE-EXEC-{suffix}",
        "orderId": request.orderId or f"FAKE-ORDER-{suffix}",
    })


def _describe_validation_error(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in err['loc']) or 'body'}: {err['msg']}"
        for err in exc.errors(include_input=False, include_url=False)
    )


async def handle_fake_fill(request: web.Request) -> web.Response:
    """POST /relays/{relay_id}/fake-fill — dispatch made-up fills."""
    relay_id = RelayId(request.match_info["relay_id"])
    relay = request.app[_RELAYS_KEY].get(relay_id)
    if relay is None:
        return web.json_response(
            {"error": f"Unknown relay: {relay_id!r} — load it with RELAYS or "
             "FAKE_FILL_RELAYS"}, status=404,
        )

    try:
        body = await request.json()
    except Exception:
        return web.json_response(
            {"error": "Request body must be valid JSON"}, status=400,
        )
    try:
        fake_fill_request = with_ids(FakeFillRequest.model_validate(body))
    except ValidationError as exc:
        return web.json_response(
            {"error": f"Invalid fake fill — {_describe_validation_error(exc)}"}, status=400,
        )

    try:
        fills = build_fake_fills(relay.broker, fake_fill_request)
    except Exception:
        log.exception("Fake fill for relay %s could not be built", relay_id)
        return web.json_response({"error": "Internal server error"}, status=500)

    # Sent again with the same count, they give the same fills.
    ids: dict[str, object] = {
        "relay": relay.id, "execId": fake_fill_request.execId,
        "orderId": fake_fill_request.orderId,
    }
    if fake_fill_request.count > 1:
        ids["count"] = fake_fill_request.count
    log.warning(
        "Fake fill for relay %s: %d x %s %s execId=%s",
        relay.id, len(fills), fake_fill_request.side.value, fake_fill_request.symbol,
        fake_fill_request.execId,
    )
    try:
        # Dedup, notify and mark run in one worker thread, as for a real fill.
        await asyncio.to_thread(send_made_up_fills_and_mark, relay.id, fills)
    except NotificationError:
        # notify() already logged each notifier's failure.
        return web.json_response({
            **ids,
            "error": "Every notifier failed — the fill is NOT marked processed. "
                     "Repeat the request with the same execId and orderId to "
                     "send it again",
        }, status=502)
    except RetryNotQueuedError:
        log.exception("Fake fill for relay %s: the retry could not be queued", relay_id)
        return web.json_response({
            **ids,
            "error": "A notifier failed and its retry could not be stored in the "
                     "deliveries db — the fill is NOT marked processed",
        }, status=500)
    except TradesNotQueuedError:
        log.exception("Fake fill for relay %s: the trade could not be queued", relay_id)
        return web.json_response({
            **ids,
            "error": "The trade could not be stored in the trade queue of the "
                     "deliveries db — the fill is NOT marked processed",
        }, status=500)
    except Exception:
        log.exception("Fake fill failed for relay %s", relay_id)
        return web.json_response({"error": "Internal server error"}, status=500)

    return web.json_response({
        **ids,
        "outcome": "Dispatched: sent to every enabled notifier of the relay, or "
                   "dropped by dedup if this execId was already processed",
    })


def setup_fake_fill(app: web.Application, relays: dict[RelayId, BrokerRelay]) -> None:
    """Register the fake-fill route on *app*.

    Call only when ``are_made_up_fills_accepted`` says so.
    """
    app[_RELAYS_KEY] = relays
    app.router.add_post(FAKE_FILL_PATH, handle_fake_fill)
    log.warning(
        "Fake-fill route enabled: POST %s — made-up fills go to %s",
        FAKE_FILL_PATH,
        "the debug inbox (DEBUG_WEBHOOK_PATH is set)" if debug_webhook_url()
        else "the notifiers' own destinations (local stack)",
    )
