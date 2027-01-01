"""Fake failing days route — local stack only.

    POST /relays/{relay_id}/fake-failing-days   — authenticated (Bearer API_TOKEN)

RelayPort pauses a notifier after days of failures. This makes the notifiers
of a relay that are failing now look as if they had been failing for some more
days, so that a developer sees the warning and the pause within minutes. The
job that warns and pauses is the real one.

Unlike a fake fill, it exists on the local stack only: never on a deployment,
whatever its env holds.
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..console.state import CONSOLE_STATE_KEY
from ..console_db.connection import connect as connect_console_db
from ..console_db.notifiers import OwnedNotifiers
from ..deliveries.store import connect as connect_deliveries_db
from ..deliveries.trade_queue.store import OwnedTradeQueue
from ..owner_id import OwnerId
from ..relay_id import RelayId
from .middlewares import AUTH_PREFIX

log = logging.getLogger("routes.fake_failing_days")

FAKE_FAILING_DAYS_PATH = f"{AUTH_PREFIX}/{{relay_id}}/fake-failing-days"

MAX_FAKE_FAILING_DAYS = 31


class FakeFailingDaysRequest(BaseModel):
    """Body of ``POST /relays/{relay}/fake-failing-days``. Not part of the public contract."""

    model_config = ConfigDict(extra="forbid")

    days: int = Field(ge=1, le=MAX_FAKE_FAILING_DAYS)


def _move_back(iso: str, days: int) -> str:
    moved = datetime.fromisoformat(iso).astimezone(UTC) - timedelta(days=days)
    return moved.strftime("%Y-%m-%dT%H:%M:%SZ")


def _add_failing_days_sync(
    owner_id: OwnerId, notifier_ids: Sequence[str], days: int,
) -> list[str]:
    """Return the ids of the notifiers that were failing, and now fail for longer."""
    changed = []
    with connect_console_db() as console_conn, connect_deliveries_db() as deliveries_conn:
        notifiers = OwnedNotifiers(console_conn, owner_id)
        queue = OwnedTradeQueue(deliveries_conn, owner_id)
        for notifier_id in notifier_ids:
            row = notifiers.get_notifier(notifier_id)
            if row is None or queue.get_notifier_state(notifier_id).failing_since is None:
                continue
            if row.turned_on_at is not None:
                # First: a failure from before it was turned on does not count.
                notifiers.update_notifier(
                    replace(row, turned_on_at=_move_back(row.turned_on_at, days)),
                )
            if queue.move_failing_times_back(notifier_id, seconds=days * 86400):
                changed.append(notifier_id)
    return changed


async def handle_fake_failing_days(request: web.Request) -> web.Response:
    """POST /relays/{relay_id}/fake-failing-days — have its failing notifiers fail for longer."""
    state = request.app[CONSOLE_STATE_KEY]
    relay_id = RelayId(request.match_info["relay_id"])
    relay = state.relays.get(relay_id)
    if relay is None or relay.owner_id is None:
        return web.json_response({"error": f"Unknown relay: {relay_id!r}"}, status=404)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Request body must be valid JSON"}, status=400)
    try:
        days = FakeFailingDaysRequest.model_validate(body).days
    except ValidationError:
        return web.json_response(
            {"error": f"days must be a whole number from 1 to {MAX_FAKE_FAILING_DAYS}"},
            status=400,
        )
    try:
        # The lock of every change of a notifier.
        async with state.mutation_lock:
            changed = await asyncio.to_thread(
                _add_failing_days_sync, relay.owner_id,
                [notifier.instance_label for notifier in relay.notifiers], days,
            )
    except Exception:
        log.exception("Fake failing days for relay %s could not be written", relay_id)
        return web.json_response({"error": "Internal server error"}, status=500)
    if not changed:
        return web.json_response(
            {"error": "No enabled notifier of this relay is failing. Break one, for example by "
             "deleting its sheet, run make fake-fill, and wait for the failure"},
            status=409,
        )
    log.warning(
        "Fake failing days for relay %s: %d notifier(s) now fail for %d more day(s)",
        relay_id, len(changed), days,
    )
    return web.json_response({
        "relay": relay_id, "days": days, "notifierIds": changed,
        "outcome": "They now fail for that much longer. Within a minute, the relay warns "
                   "about them or pauses them if it is time to",
    })


def setup_fake_failing_days(app: web.Application) -> None:
    """Register the route on *app*. Call only on the local stack, after ``setup_console``."""
    app.router.add_post(FAKE_FAILING_DAYS_PATH, handle_fake_failing_days)
    log.warning("Fake-failing-days route enabled: POST %s (local stack)", FAKE_FAILING_DAYS_PATH)
