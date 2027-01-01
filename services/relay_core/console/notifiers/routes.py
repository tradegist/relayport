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
    POST   /notifiers/{id}/try-waiting-trades
                                    — try now the trades that wait for it, and
                                      answer once the queue shows the outcome

Every change to a notifier is written to the store and then applied to the
running relays — no restart. What a change needs from Google or from the user
code sandbox is asked before the lock that guards changes (``checks.py``).

An answer can hold the owner's code and the name of a file, so none may be
cached.

Every route acts for the signed-in user only. Notifiers and delivery rows
are read and written through stores bound to that user
(``OwnedNotifiers``, ``OwnedDeliveries``), and a scope may only name that
user's relays. Another user's notifier answers ``404``, like an id that
does not exist.
"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Collection
from typing import get_args

from aiohttp import web

from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import OwnedNotifiers
from relay_core.deliveries.store import OwnedDeliveries
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.trade_queue.code_error import SavedCodeError
from relay_core.deliveries.trade_queue.failing_notifiers.rules import (
    find_failing_notifier,
    to_epoch,
)
from relay_core.deliveries.trade_queue.notifier_changes import (
    end_waiting_trades_of_deleted_notifier,
    try_waiting_trades_at_once,
    try_waiting_trades_on_request,
)
from relay_core.deliveries.trade_queue.store import (
    LastProblem,
    LimitWait,
    NotifierQueueState,
    OwnedTradeQueue,
)
from relay_core.encryption.stored_value import StoredValueError
from relay_core.notifier.base_record import NotifierType
from relay_core.notifier.debug_inbox import debug_webhook_url
from relay_core.notifier.google_sheet.record import GoogleSheetRecord
from relay_core.notifier.google_sheet.sheet_access import find_sheet_access
from relay_core.notifier.queued_notifier import QueuedNotifier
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
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId, env_relay_id
from relay_core.versioned_db import SchemaVersionError
from shared import RelayName

from ..api import (
    CONSOLE_API_PREFIX,
    ApiError,
    json_errors,
    json_response,
    no_store,
    read_json,
    to_iso,
)
from ..auth.middleware import get_signed_in_owner_id
from ..models import (
    NotifierCodeError,
    NotifierCodeStackFrame,
    NotifierDeliverySummary,
    NotifierLimitWait,
    NotifierListResponse,
    NotifierProblem,
    NotifierTestResult,
    NotifierView,
)
from ..state import CONSOLE_STATE_KEY, ConsoleState
from .checks import (
    CheckedPatch,
    check_again_in_transaction,
    check_create,
    check_patch,
    create_for_test,
    patch_for_test,
)
from .conversion import apply_patch, record_from_create, to_view
from .delivery_tester import send_test
from .google_sheet_checks import enforce_change_limit, run_google_call
from .google_sheet_conversion import (
    NEW_NOTIFIER_QUEUE_STATUS,
    UNKNOWN_QUEUE_STATUS,
    CheckedSheetPatch,
    TradeQueueStatus,
)
from .parsing import parse_create, parse_patch

log = logging.getLogger("console.notifiers.routes")

_NOTIFIERS_PATH = f"{CONSOLE_API_PREFIX}/notifiers"

# How long a request to try the waiting trades waits to learn what became of
# the try, and how often it looks. A write of one part takes a few seconds.
_TRY_OUTCOME_WAIT_S = 10.0
_TRY_OUTCOME_LOOK_INTERVAL_S = 0.5

_SERVER_PROBLEM = (
    "A problem of this RelayPort keeps the trades from being written. Its administrator was told"
)


def _list_sync(owner_id: OwnerId) -> list[NotifierRecord]:
    with connect() as conn:
        return load_records(OwnedNotifiers(conn, owner_id).list_notifiers())


def _summarise_deliveries_sync(
    owner_id: OwnerId, notifier_ids: set[str],
) -> dict[str, NotifierDeliverySummary] | None:
    """Summarise the owner's delivery rows for the given notifiers.

    Returns None when the deliveries db cannot be read: the notifier list must
    still load, with the delivery status shown as unknown.
    """
    try:
        with connect_deliveries_db() as conn:
            counts = OwnedDeliveries(conn, owner_id).count_deliveries_by_notifier(
                int(time.time()),
            )
    except (sqlite3.Error, OSError, SchemaVersionError):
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


def _to_notifier_problem(problem: LastProblem) -> NotifierProblem:
    return NotifierProblem(
        message=_SERVER_PROBLEM if problem.is_server_problem else problem.message,
        at=to_iso(problem.at),
    )


def _to_notifier_code_error(error: SavedCodeError) -> NotifierCodeError:
    return NotifierCodeError(
        whatFailed=error.detail.what_failed,
        message=error.detail.message,
        line=error.detail.line,
        stack=[
            NotifierCodeStackFrame(functionName=frame.function_name, line=frame.line)
            for frame in error.detail.stack
        ],
        at=to_iso(error.at),
    )


def _is_before_turning_on(
    problem: LastProblem | SavedCodeError, turned_on_at: str | None,
) -> bool:
    """Whether *problem* is older than the notifier's last start, and so says nothing of it now."""
    return turned_on_at is not None and problem.at < to_epoch(turned_on_at)


def _to_limit_wait(wait: LimitWait | None) -> NotifierLimitWait | None:
    return None if wait is None else NotifierLimitWait(limit=wait.limit, until=to_iso(wait.until))


def _find_pause_time(
    record: GoogleSheetRecord, state: NotifierQueueState, *, now: int,
) -> str | None:
    """Return after when RelayPort pauses the notifier. None when its owner need not know yet."""
    if not record.enabled:
        return None
    failing = find_failing_notifier(
        state, turned_on_at=record.turned_on_at, keep_unsent_days=record.settings.keepUnsentDays,
    )
    if failing is None or failing.pauses_at is None or failing.is_warning_outdated(now):
        return None
    return to_iso(failing.pauses_at)


def _read_queue_statuses_sync(
    owner_id: OwnerId,
    records: Collection[NotifierRecord],
    *,
    includes_server_problem: bool = True,
) -> dict[str, TradeQueueStatus]:
    """What the trade queue knows about each Google Sheet notifier, by its id.

    Without *includes_server_problem*, the last problem is that of a
    delivery even while a server problem holds the notifier back. A problem and
    an error of the code from before the notifier was turned on are left out.
    Empty when the deliveries db cannot be read: the notifiers must still load.
    """
    sheet_records = [record for record in records if isinstance(record, GoogleSheetRecord)]
    if not sheet_records:
        return {}
    now = int(time.time())
    statuses: dict[str, TradeQueueStatus] = {}
    try:
        with connect_deliveries_db() as conn:
            queue = OwnedTradeQueue(conn, owner_id)
            for record in sheet_records:
                notifier_id = record.id
                problem = (
                    queue.find_last_problem(notifier_id) if includes_server_problem
                    else queue.find_last_delivery_problem(notifier_id)
                )
                if problem is not None and _is_before_turning_on(problem, record.turned_on_at):
                    problem = None
                code_error = (
                    queue.find_code_error(notifier_id)
                    if record.settings.saveLastCodeError else None
                )
                if code_error is not None and _is_before_turning_on(
                    code_error, record.turned_on_at,
                ):
                    code_error = None
                waiting_trade_count = queue.count_waiting_trades(notifier_id)
                statuses[notifier_id] = TradeQueueStatus(
                    last_problem=None if problem is None else _to_notifier_problem(problem),
                    last_code_error=(
                        None if code_error is None else _to_notifier_code_error(code_error)
                    ),
                    waiting_trade_count=waiting_trade_count,
                    # A hold can outlast the trades that waited.
                    limit_wait=None if waiting_trade_count == 0 else _to_limit_wait(
                        queue.find_limit_wait(notifier_id, now=now),
                    ),
                    pauses_at=_find_pause_time(
                        record, queue.get_notifier_state(notifier_id), now=now,
                    ),
                )
    except (sqlite3.Error, OSError, SchemaVersionError, StoredValueError):
        log.exception("Console: cannot read the trade queue from the deliveries db")
    return statuses


async def _read_queue_status(
    record: NotifierRecord, *, includes_server_problem: bool = True,
) -> TradeQueueStatus:
    statuses = await asyncio.to_thread(
        _read_queue_statuses_sync, record.owner_id, [record],
        includes_server_problem=includes_server_problem,
    )
    return statuses.get(record.id, UNKNOWN_QUEUE_STATUS)


async def _to_current_view(record: NotifierRecord) -> NotifierView:
    return to_view(record, await _read_queue_status(record))


def _shows_outcome_of_try(before: TradeQueueStatus, now: TradeQueueStatus) -> bool:
    """Whether the queue shows what became of a try that was asked for after *before*.

    *before* holds no server problem: asking for the try ends that
    one, whatever becomes of the try. One in *now* is therefore a new one.
    """
    if now.waiting_trade_count is None or before.waiting_trade_count is None:
        # The queue cannot be read: waiting would tell nothing.
        return True
    return (
        # Nothing waits any more.
        now.waiting_trade_count == 0
        # A part was written.
        or now.waiting_trade_count < before.waiting_trade_count
        # A limit keeps the try from being made for now.
        or now.limit_wait is not None
        # It failed again, or what had failed no longer waits.
        or now.last_problem != before.last_problem
    )


async def _wait_for_outcome_of_try(
    record: NotifierRecord, before: TradeQueueStatus,
) -> TradeQueueStatus:
    """Return what the queue knows once it shows what became of a try.

    The worker writes in threads of its own, so its outcome is read from the
    queue. After ``_TRY_OUTCOME_WAIT_S`` the answer is what the queue knows
    then: the try may still be going on. No lock and no thread is held
    meanwhile.
    """
    ends_at = time.monotonic() + _TRY_OUTCOME_WAIT_S
    while True:
        status = await _read_queue_status(record)
        if _shows_outcome_of_try(before, status) or time.monotonic() >= ends_at:
            return status
        await asyncio.sleep(_TRY_OUTCOME_LOOK_INTERVAL_S)


def _is_available(notifier_type: NotifierType) -> bool:
    """Whether a notifier of this type can be added on this deployment."""
    match notifier_type:
        case "webhook":
            return True
        case "google_sheet":
            sheet_access = find_sheet_access()
            return sheet_access is not None and sheet_access.is_set_up()


def _list_available_types() -> list[NotifierType]:
    known_types: tuple[NotifierType, ...] = get_args(NotifierType)
    return [notifier_type for notifier_type in known_types if _is_available(notifier_type)]


def _reject_unknown_relays(
    relays: list[RelayId] | None,
    running: Collection[RelayId],
    *,
    already_in_scope: Collection[RelayId] = (),
) -> None:
    """Refuse a notifier scope that names a relay its owner does not run.

    *running* are the ids of the owner's running relays: another owner's
    relay is as unknown as one that does not exist. *already_in_scope* are
    the ids the stored notifier is scoped to: a relay that is not running
    at the moment (taken out of ``RELAYS`` for a while) may stay in a
    scope, but it cannot be added to one.

    Raises:
        ApiError: 400, with one field error per unknown relay (``relays.0``).
    """
    if relays is None:
        return
    unknown = {
        f"relays.{position}": "Unknown relay"
        for position, relay_id in enumerate(relays)
        if relay_id not in running and relay_id not in already_in_scope
    }
    if unknown:
        raise ApiError(400, "Invalid request", fields=unknown)


_NAME_IN_USE = "Another notifier of this type has this name"


def _to_name_key(name: str) -> str:
    """What two names share when a person would take them for the same one."""
    return name.strip().casefold()


def _reject_name_in_use(
    notifiers: OwnedNotifiers, *, notifier_type: NotifierType, name: str, notifier_id: str | None,
) -> None:
    """Refuse a name that another notifier of the same owner and type has.

    Two notifiers of one type with one name cannot be told apart in the list,
    in an email or in a log. Capitals and the spaces around a name make no
    difference. Another owner's names are not looked at. *notifier_id* is the
    notifier that gets the name, None for one that is not stored yet.

    Raises:
        ApiError: 400, with a field error on ``name``.
    """
    name_key = _to_name_key(name)
    for row in notifiers.list_notifiers():
        if row.id != notifier_id and row.type == notifier_type and _to_name_key(row.name) == name_key:
            raise ApiError(400, "Invalid request", fields={"name": _NAME_IN_USE})


def _reject_name_in_use_sync(
    owner_id: OwnerId, *, notifier_type: NotifierType, name: str, notifier_id: str | None,
) -> None:
    """Refuse a name in use before anything else is asked about a save.

    A save can ask Google or the sandbox, which takes time and counts against
    a limit. The transaction that stores the notifier checks the name again.

    Raises:
        ApiError: As ``_reject_name_in_use``.
    """
    with connect() as conn:
        _reject_name_in_use(
            OwnedNotifiers(conn, owner_id),
            notifier_type=notifier_type, name=name, notifier_id=notifier_id,
        )


def _get_sync(owner_id: OwnerId, notifier_id: str) -> NotifierRecord | None:
    with connect() as conn:
        row = OwnedNotifiers(conn, owner_id).get_notifier(notifier_id)
    return None if row is None else record_from_row(row)


def _create_sync(record: NotifierRecord) -> list[NotifierRecord]:
    """Insert *record* and return every notifier of its owner."""
    # Building the instance first proves the record is usable before it is
    # committed.
    build_notifier(record)
    with connect() as conn:
        # Commits with the insert. An error before it leaves nothing.
        conn.execute("BEGIN IMMEDIATE")
        check_again_in_transaction(conn, record, None)
        notifiers = OwnedNotifiers(conn, record.owner_id)
        # Two requests cannot both pass here, as they can before the checks.
        _reject_name_in_use(
            notifiers, notifier_type=record.type, name=record.name, notifier_id=None,
        )
        notifiers.insert_notifier(row_from_record(record))
        return load_records(notifiers.list_notifiers())


def _update_sync(
    owner_id: OwnerId,
    notifier_id: str,
    checked: CheckedPatch,
    running: frozenset[RelayId],
) -> tuple[NotifierRecord, list[NotifierRecord]] | None:
    """Apply *checked* and return the updated record plus the owner's notifiers.

    Read-modify-write on one connection; callers hold the mutation lock, so
    no other writer interleaves. Returns None when the owner has no such
    notifier. *running* are the ids of the owner's running relays.

    Raises:
        ApiError: When the patch scopes the notifier to an unknown relay,
            is for another type of notifier, or was checked against something
            that changed meanwhile.
    """
    patch = checked.patch if isinstance(checked, CheckedSheetPatch) else checked
    with connect() as conn:
        # Commits with the update. An error before it leaves nothing.
        conn.execute("BEGIN IMMEDIATE")
        notifiers = OwnedNotifiers(conn, owner_id)
        row = notifiers.get_notifier(notifier_id)
        if row is None:
            return None
        stored = record_from_row(row)
        if "relays" in patch.model_fields_set:
            _reject_unknown_relays(
                patch.relays, running, already_in_scope=stored.relays or (),
            )
        updated = apply_patch(stored, checked, now=now_iso())
        if updated.name != stored.name:
            # Only a new name is refused: a notifier that shares its name
            # since before this rule can still be saved.
            _reject_name_in_use(
                notifiers, notifier_type=updated.type, name=updated.name, notifier_id=updated.id,
            )
        check_again_in_transaction(conn, updated, stored)
        built = build_notifier(updated)
        if not notifiers.update_notifier(row_from_record(updated)):
            return None
        records = load_records(notifiers.list_notifiers())
    if isinstance(built, QueuedNotifier):
        # After the commit: its owner may just have fixed the notifier, so the
        # trades that wait for it are tried now, and kept for as long as it now
        # says. No other notifier has trades waiting.
        try_waiting_trades_at_once(
            owner_id, notifier_id, keep_unsent_days=built.keep_unsent_days,
            is_turned_on=updated.enabled and not stored.enabled,
            forgets_code_error=not built.saves_last_code_error,
        )
    return updated, records


def _delete_sync(owner_id: OwnerId, notifier_id: str) -> list[NotifierRecord] | None:
    """Delete a notifier and return the owner's remaining ones.

    None when the owner has no such notifier.
    """
    with connect() as conn:
        notifiers = OwnedNotifiers(conn, owner_id)
        if not notifiers.delete_notifier(notifier_id):
            return None
        records = load_records(notifiers.list_notifiers())
    # After the commit: the trades that waited for it are deleted with it.
    end_waiting_trades_of_deleted_notifier(owner_id, notifier_id)
    return records


@no_store
@json_errors
async def handle_list_notifiers(request: web.Request) -> web.StreamResponse:
    """GET /notifiers"""
    owner_id = get_signed_in_owner_id(request)
    records = await asyncio.to_thread(_list_sync, owner_id)
    summaries = await asyncio.to_thread(
        _summarise_deliveries_sync, owner_id, {record.id for record in records},
    )
    statuses = await asyncio.to_thread(_read_queue_statuses_sync, owner_id, records)
    return json_response(NotifierListResponse(
        notifiers=[
            to_view(record, statuses.get(record.id, UNKNOWN_QUEUE_STATUS)) for record in records
        ],
        deliverySummaries=summaries,
        availableTypes=_list_available_types(),
        debugOverrideActive=bool(debug_webhook_url()),
    ))


@no_store
@json_errors
async def handle_create_notifier(request: web.Request) -> web.StreamResponse:
    """POST /notifiers — store a notifier and start delivering to it."""
    state = request.app[CONSOLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    payload = parse_create(await read_json(request))
    _reject_unknown_relays(payload.relays, state.relays_of(owner_id).keys())
    await asyncio.to_thread(
        _reject_name_in_use_sync, owner_id,
        notifier_type=payload.type, name=payload.name, notifier_id=None,
    )
    checked = await check_create(state, owner_id, payload)
    record = record_from_create(
        checked, notifier_id=new_notifier_id(), owner_id=owner_id, now=now_iso(),
    )
    async with state.mutation_lock:
        records = await asyncio.to_thread(_create_sync, record)
        apply_notifiers(state.relays.values(), owner_id=owner_id, records=records)
    log.info("Console: notifier created (type=%s, %d total)", record.type, len(records))
    return json_response(to_view(record, NEW_NOTIFIER_QUEUE_STATUS), status=201)


@no_store
@json_errors
async def handle_get_notifier(request: web.Request) -> web.StreamResponse:
    """GET /notifiers/{id}"""
    record = await asyncio.to_thread(
        _get_sync, get_signed_in_owner_id(request), request.match_info["notifier_id"],
    )
    if record is None:
        raise ApiError(404, "Notifier not found")
    return json_response(await _to_current_view(record))


@no_store
@json_errors
async def handle_update_notifier(request: web.Request) -> web.StreamResponse:
    """PATCH /notifiers/{id} — update a notifier and apply it at once."""
    state = request.app[CONSOLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    notifier_id = request.match_info["notifier_id"]
    patch = parse_patch(await read_json(request))
    stored = await asyncio.to_thread(_get_sync, owner_id, notifier_id)
    if stored is None:
        raise ApiError(404, "Notifier not found")
    if patch.name is not None and patch.name != stored.name:
        await asyncio.to_thread(
            _reject_name_in_use_sync, owner_id,
            notifier_type=stored.type, name=patch.name, notifier_id=notifier_id,
        )
    checked = await check_patch(state, stored, patch)
    async with state.mutation_lock:
        result = await asyncio.to_thread(
            _update_sync, owner_id, notifier_id, checked, frozenset(state.relays_of(owner_id)),
        )
        if result is None:
            raise ApiError(404, "Notifier not found")
        updated, records = result
        apply_notifiers(state.relays.values(), owner_id=owner_id, records=records)
    log.info("Console: notifier updated")
    return json_response(await _to_current_view(updated))


@no_store
@json_errors
async def handle_delete_notifier(request: web.Request) -> web.StreamResponse:
    """DELETE /notifiers/{id} — remove a notifier and stop delivering to it."""
    state = request.app[CONSOLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    notifier_id = request.match_info["notifier_id"]
    async with state.mutation_lock:
        records = await asyncio.to_thread(_delete_sync, owner_id, notifier_id)
        if records is None:
            raise ApiError(404, "Notifier not found")
        apply_notifiers(state.relays.values(), owner_id=owner_id, records=records)
    log.info("Console: notifier deleted (%d remaining)", len(records))
    return web.Response(status=204)


def _find_test_payload_relay(
    state: ConsoleState, record: NotifierRecord,
) -> tuple[RelayName, RelayId]:
    """Pick the relay a test payload is sent as (its ``broker`` and ``relayId``).

    The payload contract requires both. Prefer a running relay the notifier
    is scoped to, then any running relay of its owner. When the owner runs
    none, it is the relay env would define for the first known adapter.
    """
    owner_relays = state.relays_of(record.owner_id)
    for relay_id in record.relays or ():
        scoped = owner_relays.get(relay_id)
        if scoped is not None:
            return scoped.broker, scoped.id
    for relay in owner_relays.values():
        return relay.broker, relay.id
    fallback: RelayName = get_args(RelayName)[0]
    return fallback, env_relay_id(fallback)


async def _run_test(state: ConsoleState, record: NotifierRecord) -> NotifierTestResult:
    """Send a test with *record*, in the threads its type uses."""
    relay = _find_test_payload_relay(state, record)
    match record:
        case WebhookRecord():
            return await asyncio.to_thread(send_test, record, *relay)
        case GoogleSheetRecord():
            enforce_change_limit(state, record.owner_id)
            return await run_google_call(state, record.owner_id, send_test, record, *relay)


@no_store
@json_errors
async def handle_test_unsaved(request: web.Request) -> web.StreamResponse:
    """POST /notifiers/test — test the submitted values without saving them."""
    state = request.app[CONSOLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    payload = parse_create(await read_json(request))
    _reject_unknown_relays(payload.relays, state.relays_of(owner_id).keys())
    record = record_from_create(
        create_for_test(payload), notifier_id="unsaved", owner_id=owner_id, now=now_iso(),
    )
    return json_response(await _run_test(state, record))


@no_store
@json_errors
async def handle_test_saved(request: web.Request) -> web.StreamResponse:
    """POST /notifiers/{id}/test — test a stored notifier.

    An optional JSON body is a patch applied for this test only, so the
    operator can test edits (keeping the stored secrets) before saving.
    """
    state = request.app[CONSOLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    patch = parse_patch(await read_json(request)) if request.can_read_body else None
    record = await asyncio.to_thread(
        _get_sync, owner_id, request.match_info["notifier_id"],
    )
    if record is None:
        raise ApiError(404, "Notifier not found")
    if patch is not None:
        if "relays" in patch.model_fields_set:
            _reject_unknown_relays(
                patch.relays, state.relays_of(owner_id).keys(),
                already_in_scope=record.relays or (),
            )
        record = apply_patch(record, patch_for_test(record, patch), now=record.updated_at)
    return json_response(await _run_test(state, record))


@no_store
@json_errors
async def handle_try_waiting_trades(request: web.Request) -> web.StreamResponse:
    """POST /notifiers/{id}/try-waiting-trades — try now the trades that wait for it.

    For an owner who fixed what kept them from being written and does not
    want to wait for the next try. Answers the notifier once the queue shows
    what became of the try, or as it is after ``_TRY_OUTCOME_WAIT_S``.
    """
    state = request.app[CONSOLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    notifier_id = request.match_info["notifier_id"]
    record = await asyncio.to_thread(_get_sync, owner_id, notifier_id)
    if record is None:
        raise ApiError(404, "Notifier not found")
    if not isinstance(build_notifier(record), QueuedNotifier):
        raise ApiError(400, "This type of notifier keeps no trades waiting")
    enforce_change_limit(state, owner_id)
    before = await _read_queue_status(record, includes_server_problem=False)
    outcome = await asyncio.to_thread(try_waiting_trades_on_request, owner_id, notifier_id)
    match outcome:
        case "send_unanswered":
            raise ApiError(
                409,
                "The last write is still going on or got no answer, so its trades may already "
                "be written. The next try comes on its own",
            )
        case "queue_not_writable":
            raise ApiError(
                503, "The waiting trades could not be tried now. They are tried on schedule",
            )
        case "trying":
            log.info("Console: the waiting trades of notifier %s are tried on request", notifier_id)
    return json_response(to_view(record, await _wait_for_outcome_of_try(record, before)))


def register_notifier_routes(router: web.UrlDispatcher) -> None:
    router.add_get(_NOTIFIERS_PATH, handle_list_notifiers)
    router.add_post(_NOTIFIERS_PATH, handle_create_notifier)
    # Registered before the {notifier_id} routes so "test" is never read as an id.
    router.add_post(f"{_NOTIFIERS_PATH}/test", handle_test_unsaved)
    router.add_get(f"{_NOTIFIERS_PATH}/{{notifier_id}}", handle_get_notifier)
    router.add_patch(f"{_NOTIFIERS_PATH}/{{notifier_id}}", handle_update_notifier)
    router.add_delete(f"{_NOTIFIERS_PATH}/{{notifier_id}}", handle_delete_notifier)
    router.add_post(f"{_NOTIFIERS_PATH}/{{notifier_id}}/test", handle_test_saved)
    router.add_post(
        f"{_NOTIFIERS_PATH}/{{notifier_id}}/try-waiting-trades", handle_try_waiting_trades,
    )
