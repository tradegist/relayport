"""Web console HTTP API.

Routes (all under ``CONSOLE_API_PREFIX``; all but the login need a session):

    POST   /session                 — log in
    GET    /session                 — current session
    DELETE /session                 — log out
    GET    /notifiers               — list (no secrets), with each notifier's
                                      delivery summary from the deliveries db
    POST   /notifiers               — create
    POST   /notifiers/test          — test delivery with unsaved values
    GET    /notifiers/{id}          — read one
    PATCH  /notifiers/{id}          — update
    DELETE /notifiers/{id}          — delete
    POST   /notifiers/{id}/test     — test delivery with the saved values
                                      (optionally with an unsaved patch applied)
    GET    /relays                  — configured relay names

Every change to a notifier is written to the store and then applied to the
running relays — no restart.
"""

import asyncio
import functools
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypeVar, get_args

from aiohttp import web
from pydantic import BaseModel, TypeAdapter, ValidationError

from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.store import count_deliveries_by_notifier
from relay_core.notifier.webhook import debug_webhook_url
from shared import RelayName

from .auth import (
    CONSOLE_API_PREFIX,
    CONSOLE_PREFIX,
    CSRF_HEADER,
    LOGIN_PATH,
    SESSION_COOKIE,
    SESSION_REQUEST_KEY,
    LoginThrottle,
    Session,
    client_key,
    create_session,
    end_session,
    error_response,
    verify_password,
)
from .models import (
    LoginRequest,
    NotifierCreate,
    NotifierDeliverySummary,
    NotifierListResponse,
    NotifierPatch,
    NotifierTestResult,
    RelayListResponse,
    RelaySummary,
    SessionResponse,
)
from .notifiers import (
    NotifierRecord,
    apply_notifiers,
    apply_patch,
    build_notifier,
    load_records,
    new_notifier_id,
    now_iso,
    record_from_create,
    record_from_row,
    row_from_record,
    send_test,
    to_view,
)
from .settings import get_console_password, get_session_ttl_s
from .store import (
    connect,
    delete_notifier,
    get_notifier,
    insert_notifier,
    list_notifiers,
    update_notifier,
)

if TYPE_CHECKING:
    from relay_core import BrokerRelay

log = logging.getLogger("console.routes")

_Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
_ModelT = TypeVar("_ModelT", bound=BaseModel)

_NOTIFIERS_PATH = f"{CONSOLE_API_PREFIX}/notifiers"

_CREATE_ADAPTER: TypeAdapter[NotifierCreate] = TypeAdapter(NotifierCreate)
_PATCH_ADAPTER: TypeAdapter[NotifierPatch] = TypeAdapter(NotifierPatch)

# Pydantic prefixes messages raised from validators with this.
_VALUE_ERROR_PREFIX = "Value error, "


@dataclass(slots=True)
class ConsoleState:
    """Per-application console state."""

    # The live relays — the same objects the engines read notifiers from.
    relays: dict[str, "BrokerRelay"]
    # Serialises "write the store, then swap relay.notifiers". Without it,
    # two overlapping changes could apply their snapshots in the opposite
    # order to their writes and leave the relays on a stale notifier set.
    mutation_lock: asyncio.Lock
    throttle: LoginThrottle


_CONSOLE_KEY: web.AppKey[ConsoleState] = web.AppKey("console")


class _ApiError(Exception):
    """Raised by a handler to return a structured, non-2xx JSON response."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        fields: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.fields = fields
        self.headers = headers


def _json_errors(handler: _Handler) -> _Handler:
    """Top-level error mapping for a handler.

    ``_ApiError`` becomes its JSON response. Anything else is logged in
    full server-side and answered with a generic 500 — no traceback, path
    or class name reaches the caller.
    """

    @functools.wraps(handler)
    async def wrapper(request: web.Request) -> web.StreamResponse:
        try:
            return await handler(request)
        except _ApiError as exc:
            return error_response(
                exc.status, exc.message, fields=exc.fields, headers=exc.headers,
            )
        except SystemExit as exc:
            # Env getters raise SystemExit on invalid configuration.
            log.error("Console API %s %s: misconfigured — %s", request.method, request.path, exc)
            return error_response(500, "Server misconfigured")
        except Exception:
            log.exception("Console API %s %s failed", request.method, request.path)
            return error_response(500, "Internal server error")

    return wrapper


# ── Request parsing ──────────────────────────────────────────────────


def _field_errors(exc: ValidationError) -> tuple[dict[str, str], list[str]]:
    """Split validation errors into per-field messages and general ones.

    Uses ``include_input=False``: the rejected input can be a secret.
    """
    fields: dict[str, str] = {}
    general: list[str] = []
    for err in exc.errors(include_input=False, include_url=False):
        message = err["msg"].removeprefix(_VALUE_ERROR_PREFIX)
        path = ".".join(str(part) for part in err["loc"])
        if path:
            fields.setdefault(path, message)
        else:
            general.append(message)
    return fields, general


def _validation_error(exc: ValidationError) -> _ApiError:
    fields, general = _field_errors(exc)
    message = "; ".join(general) if general else "Invalid request"
    return _ApiError(400, message, fields=fields or None)


async def _read_json(request: web.Request) -> object:
    if not request.can_read_body:
        raise _ApiError(400, "Request body is required")
    try:
        return await request.json()
    except Exception:
        raise _ApiError(400, "Request body must be valid JSON") from None


def _parse_model(model: type[_ModelT], data: object) -> _ModelT:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise _validation_error(exc) from None


def _parse_create(data: object) -> NotifierCreate:
    try:
        return _CREATE_ADAPTER.validate_python(data)
    except ValidationError as exc:
        raise _validation_error(exc) from None


def _parse_patch(data: object) -> NotifierPatch:
    try:
        return _PATCH_ADAPTER.validate_python(data)
    except ValidationError as exc:
        raise _validation_error(exc) from None


def _json(model: BaseModel, status: int = 200) -> web.Response:
    return web.json_response(model.model_dump(mode="json"), status=status)


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── Store access (blocking — each opens its own connection in its thread) ──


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
            lastAt=None if count.last_at is None else _iso(count.last_at),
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


# ── Session handlers ─────────────────────────────────────────────────


def _session_response(expires_at: int) -> SessionResponse:
    return SessionResponse(authenticated=True, expiresAt=_iso(expires_at))


@_json_errors
async def handle_login(request: web.Request) -> web.StreamResponse:
    """POST /session — exchange the console password for a session cookie."""
    state = request.app[_CONSOLE_KEY]
    now = time.time()
    client = client_key(request)

    # Counted before the password is even read: check-and-record is one
    # call, so parallel guesses cannot outrun the limit.
    wait_s = state.throttle.register_attempt(client, now)
    if wait_s:
        log.warning("Console login throttled")
        raise _ApiError(
            429, "Too many login attempts — try again later",
            headers={"Retry-After": str(wait_s)},
        )

    body = _parse_model(LoginRequest, await _read_json(request))
    password = get_console_password()
    if not verify_password(body.password, password):
        log.warning("Console login failed")
        raise _ApiError(401, "Invalid password")

    state.throttle.reset(client)
    ttl_s = get_session_ttl_s()
    session = await asyncio.to_thread(
        create_session, password, ttl_s=ttl_s, now=int(now),
    )
    log.info("Console login succeeded")

    response = _json(_session_response(session.expires_at))
    response.set_cookie(
        SESSION_COOKIE,
        session.token,
        max_age=ttl_s,
        path=CONSOLE_PREFIX,
        secure=True,
        httponly=True,
        samesite="Strict",
    )
    return response


@_json_errors
async def handle_session(request: web.Request) -> web.StreamResponse:
    """GET /session — confirm the session is valid and when it expires."""
    session: Session = request[SESSION_REQUEST_KEY]
    return _json(_session_response(session.expires_at))


@_json_errors
async def handle_logout(request: web.Request) -> web.StreamResponse:
    """DELETE /session — end the session and clear the cookie."""
    session: Session = request[SESSION_REQUEST_KEY]
    await asyncio.to_thread(end_session, session.token)
    response = web.Response(status=204)
    response.del_cookie(
        SESSION_COOKIE,
        path=CONSOLE_PREFIX,
        secure=True,
        httponly=True,
        samesite="Strict",
    )
    return response


# ── Notifier handlers ────────────────────────────────────────────────


@_json_errors
async def handle_list_notifiers(request: web.Request) -> web.StreamResponse:
    """GET /notifiers"""
    records = await asyncio.to_thread(_list_sync)
    summaries = await asyncio.to_thread(
        _summarise_deliveries_sync, {record.id for record in records},
    )
    return _json(NotifierListResponse(
        notifiers=[to_view(record) for record in records],
        deliverySummaries=summaries,
        debugOverrideActive=bool(debug_webhook_url()),
    ))


@_json_errors
async def handle_create_notifier(request: web.Request) -> web.StreamResponse:
    """POST /notifiers — store a notifier and start delivering to it."""
    state = request.app[_CONSOLE_KEY]
    payload = _parse_create(await _read_json(request))
    record = record_from_create(
        payload, notifier_id=new_notifier_id(), now=now_iso(),
    )
    async with state.mutation_lock:
        records = await asyncio.to_thread(_create_sync, record)
        apply_notifiers(state.relays.values(), records)
    log.info("Console: notifier created (type=webhook, %d total)", len(records))
    return _json(to_view(record), status=201)


@_json_errors
async def handle_get_notifier(request: web.Request) -> web.StreamResponse:
    """GET /notifiers/{id}"""
    record = await asyncio.to_thread(_get_sync, request.match_info["notifier_id"])
    if record is None:
        raise _ApiError(404, "Notifier not found")
    return _json(to_view(record))


@_json_errors
async def handle_update_notifier(request: web.Request) -> web.StreamResponse:
    """PATCH /notifiers/{id} — update a notifier and apply it at once."""
    state = request.app[_CONSOLE_KEY]
    notifier_id = request.match_info["notifier_id"]
    patch = _parse_patch(await _read_json(request))
    async with state.mutation_lock:
        result = await asyncio.to_thread(_update_sync, notifier_id, patch)
        if result is None:
            raise _ApiError(404, "Notifier not found")
        updated, records = result
        apply_notifiers(state.relays.values(), records)
    log.info("Console: notifier updated")
    return _json(to_view(updated))


@_json_errors
async def handle_delete_notifier(request: web.Request) -> web.StreamResponse:
    """DELETE /notifiers/{id} — remove a notifier and stop delivering to it."""
    state = request.app[_CONSOLE_KEY]
    notifier_id = request.match_info["notifier_id"]
    async with state.mutation_lock:
        records = await asyncio.to_thread(_delete_sync, notifier_id)
        if records is None:
            raise _ApiError(404, "Notifier not found")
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


@_json_errors
async def handle_test_unsaved(request: web.Request) -> web.StreamResponse:
    """POST /notifiers/test — test the submitted values without saving them."""
    state = request.app[_CONSOLE_KEY]
    payload = _parse_create(await _read_json(request))
    record = record_from_create(payload, notifier_id="unsaved", now=now_iso())
    result: NotifierTestResult = await asyncio.to_thread(
        send_test, record, _test_relay(state, record),
    )
    return _json(result)


@_json_errors
async def handle_test_saved(request: web.Request) -> web.StreamResponse:
    """POST /notifiers/{id}/test — test a stored notifier.

    An optional JSON body is a patch applied for this test only, so the
    operator can test edits (keeping the stored secrets) before saving.
    """
    state = request.app[_CONSOLE_KEY]
    patch = _parse_patch(await _read_json(request)) if request.can_read_body else None
    record = await asyncio.to_thread(_get_sync, request.match_info["notifier_id"])
    if record is None:
        raise _ApiError(404, "Notifier not found")
    if patch is not None:
        record = apply_patch(record, patch, now=record.updated_at)
    result: NotifierTestResult = await asyncio.to_thread(
        send_test, record, _test_relay(state, record),
    )
    return _json(result)


# ── Relay handlers ───────────────────────────────────────────────────


@_json_errors
async def handle_list_relays(request: web.Request) -> web.StreamResponse:
    """GET /relays — the relays this instance runs (for the scope selector)."""
    state = request.app[_CONSOLE_KEY]
    return _json(RelayListResponse(
        relays=[RelaySummary(name=relay.name) for relay in state.relays.values()],
    ))


# ── Wiring ───────────────────────────────────────────────────────────


def setup_console(app: web.Application, relays: dict[str, "BrokerRelay"]) -> None:
    """Register the console API on *app*.

    The caller must also install ``console_auth_middleware`` on the
    application. Validates the console's env config so a bad value stops the
    relay at boot instead of failing the first request.

    Raises:
        SystemExit: When CONSOLE_PASSWORD or CONSOLE_SESSION_HOURS is invalid.
    """
    get_console_password()
    get_session_ttl_s()

    app[_CONSOLE_KEY] = ConsoleState(
        relays=relays,
        mutation_lock=asyncio.Lock(),
        throttle=LoginThrottle(),
    )

    router = app.router
    router.add_post(LOGIN_PATH, handle_login)
    router.add_get(LOGIN_PATH, handle_session)
    router.add_delete(LOGIN_PATH, handle_logout)

    router.add_get(_NOTIFIERS_PATH, handle_list_notifiers)
    router.add_post(_NOTIFIERS_PATH, handle_create_notifier)
    # Registered before the {notifier_id} routes so "test" is never read as an id.
    router.add_post(f"{_NOTIFIERS_PATH}/test", handle_test_unsaved)
    router.add_get(f"{_NOTIFIERS_PATH}/{{notifier_id}}", handle_get_notifier)
    router.add_patch(f"{_NOTIFIERS_PATH}/{{notifier_id}}", handle_update_notifier)
    router.add_delete(f"{_NOTIFIERS_PATH}/{{notifier_id}}", handle_delete_notifier)
    router.add_post(f"{_NOTIFIERS_PATH}/{{notifier_id}}/test", handle_test_saved)

    router.add_get(f"{CONSOLE_API_PREFIX}/relays", handle_list_relays)

    log.info(
        "Web console API enabled under %s (state-changing requests need the %s header)",
        CONSOLE_API_PREFIX, CSRF_HEADER,
    )
