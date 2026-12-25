"""Console API — notifier endpoints.

    GET    /notifiers               — list (no secrets), with each notifier's
                                      delivery summary from the deliveries db
    POST   /notifiers               — create
    POST   /notifiers/test          — test delivery with unsaved values
    GET    /notifiers/{id}          — read one
    PATCH  /notifiers/{id}          — update
    DELETE /notifiers/{id}          — delete
    POST   /notifiers/{id}/test     — test delivery with the saved values
                                      (optionally with an unsaved patch applied)

Every change to a notifier is written to the store and then applied to the
running relays — no restart.
"""

import asyncio
import logging
import sqlite3
import time
from typing import get_args

from aiohttp import web
from pydantic import TypeAdapter, ValidationError

from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import (
    delete_notifier,
    get_notifier,
    insert_notifier,
    list_notifiers,
    update_notifier,
)
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.store import count_deliveries_by_notifier
from relay_core.notifier.records import (
    NotifierRecord,
    build_notifier,
    load_records,
    new_notifier_id,
    now_iso,
    record_from_row,
    row_from_record,
)
from relay_core.notifier.relay_scope import apply_notifiers
from relay_core.notifier.webhook import debug_webhook_url
from shared import RelayName

from ..api import (
    CONSOLE_API_PREFIX,
    ApiError,
    json_errors,
    json_response,
    read_json,
    to_iso,
    validation_error,
)
from ..models import (
    NotifierCreate,
    NotifierDeliverySummary,
    NotifierListResponse,
    NotifierPatch,
    NotifierTestResult,
)
from ..state import CONSOLE_STATE_KEY, ConsoleState
from .conversion import apply_patch, record_from_create, to_view
from .delivery_tester import send_test

log = logging.getLogger("console.notifiers.routes")

_NOTIFIERS_PATH = f"{CONSOLE_API_PREFIX}/notifiers"

_CREATE_ADAPTER: TypeAdapter[NotifierCreate] = TypeAdapter(NotifierCreate)

_PATCH_ADAPTER: TypeAdapter[NotifierPatch] = TypeAdapter(NotifierPatch)


def _parse_create(data: object) -> NotifierCreate:
    try:
        return _CREATE_ADAPTER.validate_python(data)
    except ValidationError as exc:
        raise validation_error(exc) from None


def _parse_patch(data: object) -> NotifierPatch:
    try:
        return _PATCH_ADAPTER.validate_python(data)
    except ValidationError as exc:
        raise validation_error(exc) from None


def _list_sync() -> list[NotifierRecord]:
    with connect() as conn:
        return load_records(list_notifiers(conn))


def _summarise_deliveries_sync(
    notifier_ids: set[str],
) -> dict[str, NotifierDeliverySummary] | None:
    """Summarise the deliveries db for the given notifiers.

    Returns None when the deliveries db cannot be read: the notifier list must
    still load, with the delivery status shown as unknown.
    """
    try:
        with connect_deliveries_db() as conn:
            counts = count_deliveries_by_notifier(conn, int(time.time()))
    except (sqlite3.Error, OSError):
        log.exception("Console: cannot read the deliveries db")
        return None
    return {
        notifier_id: NotifierDeliverySummary(
            lastState=count.last_state,
            lastAt=None if count.last_at is None else to_iso(count.last_at),
            retryingCount=count.retrying_count,
            notDeliveredLast24hCount=count.recent_not_delivered_count,
        )
        for notifier_id, count in counts.items()
        if notifier_id in notifier_ids
    }


def _get_sync(notifier_id: str) -> NotifierRecord | None:
    with connect() as conn:
        row = get_notifier(conn, notifier_id)
    return None if row is None else record_from_row(row)


def _create_sync(record: NotifierRecord) -> list[NotifierRecord]:
    """Insert *record* and return every stored notifier."""
    # Building the instance first proves the record is usable before it is
    # committed.
    build_notifier(record)
    with connect() as conn:
        insert_notifier(conn, row_from_record(record))
        return load_records(list_notifiers(conn))


def _update_sync(
    notifier_id: str, patch: NotifierPatch,
) -> tuple[NotifierRecord, list[NotifierRecord]] | None:
    """Apply *patch* and return the updated record plus every stored notifier.

    Read-modify-write on one connection; callers hold the mutation lock, so
    no other writer interleaves. Returns None when the notifier is gone.
    """
    with connect() as conn:
        row = get_notifier(conn, notifier_id)
        if row is None:
            return None
        updated = apply_patch(record_from_row(row), patch, now=now_iso())
        build_notifier(updated)
        if not update_notifier(conn, row_from_record(updated)):
            return None
        return updated, load_records(list_notifiers(conn))


def _delete_sync(notifier_id: str) -> list[NotifierRecord] | None:
    """Delete a notifier and return the remaining ones; None if it is gone."""
    with connect() as conn:
        if not delete_notifier(conn, notifier_id):
            return None
        return load_records(list_notifiers(conn))


@json_errors
async def handle_list_notifiers(request: web.Request) -> web.StreamResponse:
    """GET /notifiers"""
    records = await asyncio.to_thread(_list_sync)
    summaries = await asyncio.to_thread(
        _summarise_deliveries_sync, {record.id for record in records},
    )
    return json_response(NotifierListResponse(
        notifiers=[to_view(record) for record in records],
        deliverySummaries=summaries,
        debugOverrideActive=bool(debug_webhook_url()),
    ))


@json_errors
async def handle_create_notifier(request: web.Request) -> web.StreamResponse:
    """POST /notifiers — store a notifier and start delivering to it."""
    state = request.app[CONSOLE_STATE_KEY]
    payload = _parse_create(await read_json(request))
    record = record_from_create(
        payload, notifier_id=new_notifier_id(), now=now_iso(),
    )
    async with state.mutation_lock:
        records = await asyncio.to_thread(_create_sync, record)
        apply_notifiers(state.relays.values(), records)
    log.info("Console: notifier created (type=webhook, %d total)", len(records))
    return json_response(to_view(record), status=201)


@json_errors
async def handle_get_notifier(request: web.Request) -> web.StreamResponse:
    """GET /notifiers/{id}"""
    record = await asyncio.to_thread(_get_sync, request.match_info["notifier_id"])
    if record is None:
        raise ApiError(404, "Notifier not found")
    return json_response(to_view(record))


@json_errors
async def handle_update_notifier(request: web.Request) -> web.StreamResponse:
    """PATCH /notifiers/{id} — update a notifier and apply it at once."""
    state = request.app[CONSOLE_STATE_KEY]
    notifier_id = request.match_info["notifier_id"]
    patch = _parse_patch(await read_json(request))
    async with state.mutation_lock:
        result = await asyncio.to_thread(_update_sync, notifier_id, patch)
        if result is None:
            raise ApiError(404, "Notifier not found")
        updated, records = result
        apply_notifiers(state.relays.values(), records)
    log.info("Console: notifier updated")
    return json_response(to_view(updated))


@json_errors
async def handle_delete_notifier(request: web.Request) -> web.StreamResponse:
    """DELETE /notifiers/{id} — remove a notifier and stop delivering to it."""
    state = request.app[CONSOLE_STATE_KEY]
    notifier_id = request.match_info["notifier_id"]
    async with state.mutation_lock:
        records = await asyncio.to_thread(_delete_sync, notifier_id)
        if records is None:
            raise ApiError(404, "Notifier not found")
        apply_notifiers(state.relays.values(), records)
    log.info("Console: notifier deleted (%d remaining)", len(records))
    return web.Response(status=204)


def _test_relay(state: ConsoleState, record: NotifierRecord) -> RelayName:
    """Pick the relay name a test payload is sent as.

    The payload contract requires one. Prefer a relay the notifier is scoped
    to, then any configured relay, then the first known adapter.
    """
    if record.relays:
        return record.relays[0]
    for relay in state.relays.values():
        return relay.name
    fallback: RelayName = get_args(RelayName)[0]
    return fallback


@json_errors
async def handle_test_unsaved(request: web.Request) -> web.StreamResponse:
    """POST /notifiers/test — test the submitted values without saving them."""
    state = request.app[CONSOLE_STATE_KEY]
    payload = _parse_create(await read_json(request))
    record = record_from_create(payload, notifier_id="unsaved", now=now_iso())
    result: NotifierTestResult = await asyncio.to_thread(
        send_test, record, _test_relay(state, record),
    )
    return json_response(result)


@json_errors
async def handle_test_saved(request: web.Request) -> web.StreamResponse:
    """POST /notifiers/{id}/test — test a stored notifier.

    An optional JSON body is a patch applied for this test only, so the
    operator can test edits (keeping the stored secrets) before saving.
    """
    state = request.app[CONSOLE_STATE_KEY]
    patch = _parse_patch(await read_json(request)) if request.can_read_body else None
    record = await asyncio.to_thread(_get_sync, request.match_info["notifier_id"])
    if record is None:
        raise ApiError(404, "Notifier not found")
    if patch is not None:
        record = apply_patch(record, patch, now=record.updated_at)
    result: NotifierTestResult = await asyncio.to_thread(
        send_test, record, _test_relay(state, record),
    )
    return json_response(result)


def register_notifier_routes(router: web.UrlDispatcher) -> None:
    router.add_get(_NOTIFIERS_PATH, handle_list_notifiers)
    router.add_post(_NOTIFIERS_PATH, handle_create_notifier)
    # Registered before the {notifier_id} routes so "test" is never read as an id.
    router.add_post(f"{_NOTIFIERS_PATH}/test", handle_test_unsaved)
    router.add_get(f"{_NOTIFIERS_PATH}/{{notifier_id}}", handle_get_notifier)
    router.add_patch(f"{_NOTIFIERS_PATH}/{{notifier_id}}", handle_update_notifier)
    router.add_delete(f"{_NOTIFIERS_PATH}/{{notifier_id}}", handle_delete_notifier)
    router.add_post(f"{_NOTIFIERS_PATH}/{{notifier_id}}/test", handle_test_saved)
