"""Console API — Google account endpoints.

    POST   /google/sign-in                              — start a sign-in: returns Google's address
    POST   /google/sign-in/complete                     — finish it with what Google returned
    GET    /google/connections                          — the caller's Google accounts
    DELETE /google/connections/{id}                     — disconnect one
    POST   /google/connections/{id}/sheets/get-tabs     — check a spreadsheet and list its tabs

Every route acts for the signed-in user only: another user's connection
answers ``404``, like an id that does not exist. An answer can hold an email
address or the name of a file, so none may be cached. Codes, tokens, file
ids and email addresses are never logged.
"""

import asyncio
import functools
import logging
import time
from dataclasses import dataclass

from aiohttp import web

from integrations.google.connections import GoogleConnections, SignInCode
from integrations.google.drive import Spreadsheet
from integrations.google.errors import FileRefusedError, GoogleNotConfiguredError
from integrations.google.oauth import build_code_challenge, build_sign_in_address
from relay_core.console.api import (
    CONSOLE_API_PREFIX,
    ApiError,
    Handler,
    json_errors,
    json_response,
    parse_model,
    read_json,
    to_iso,
)
from relay_core.console.attempt_limit import AttemptLimit
from relay_core.console.auth.middleware import SESSION_REQUEST_KEY, get_signed_in_owner_id
from relay_core.console.models import (
    GoogleConnectionListResponse,
    GoogleConnectionView,
    GoogleSignInComplete,
    GoogleSignInRequest,
    GoogleSignInResult,
    GoogleSignInStarted,
    GoogleSpreadsheet,
    GoogleTab,
    GoogleTabsRequest,
    GoogleTabsResponse,
)
from relay_core.console_db.google_connections import GoogleConnectionRow
from relay_core.owner_id import OwnerId

from .call_queue import GoogleCallQueue
from .error_mapping import SIGN_IN_NOT_VALID, google_errors_as_api_errors
from .pending_sign_ins import (
    SIGN_IN_LIFETIME_S,
    PendingSignIns,
    SignInRequester,
    hash_session_token,
)
from .settings import GoogleSignInSettings

log = logging.getLogger("console.google.routes")

_GOOGLE_PATH = f"{CONSOLE_API_PREFIX}/google"

MAX_SIGN_INS_PER_HOUR = 10
MAX_TAB_LISTS_PER_MINUTE = 5


@dataclass(frozen=True, slots=True)
class _GoogleState:
    """What the handlers below share, for one application."""

    connections: GoogleConnections
    # None when this deployment has no Google client.
    settings: GoogleSignInSettings | None
    pending_sign_ins: PendingSignIns
    calls: GoogleCallQueue
    # Both by owner.
    sign_in_limit: AttemptLimit
    tab_list_limit: AttemptLimit


_GOOGLE_STATE_KEY: web.AppKey[_GoogleState] = web.AppKey("console_google")


def _google_handler(handler: Handler) -> Handler:
    """``json_errors``, the answers of Google's failures, and no caching."""

    @json_errors
    async def with_api_errors(request: web.Request) -> web.StreamResponse:
        with google_errors_as_api_errors():
            return await handler(request)

    @functools.wraps(handler)
    async def wrapper(request: web.Request) -> web.StreamResponse:
        response = await with_api_errors(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    return wrapper


def _require_settings(state: _GoogleState) -> GoogleSignInSettings:
    if state.settings is None:
        raise GoogleNotConfiguredError("no Google OAuth client is set")
    return state.settings


def _get_requester(request: web.Request) -> SignInRequester:
    return SignInRequester(
        owner_id=get_signed_in_owner_id(request),
        session_hash=hash_session_token(request[SESSION_REQUEST_KEY].token),
    )


def _enforce(limit: AttemptLimit, owner_id: OwnerId, message: str) -> None:
    """Count an attempt, and refuse it with a ``429`` when there were too many."""
    wait_s = limit.register_attempt(owner_id, time.monotonic())
    if wait_s:
        raise ApiError(429, message, headers={"Retry-After": str(wait_s)})


def _to_view(row: GoogleConnectionRow) -> GoogleConnectionView:
    return GoogleConnectionView(
        id=row.id,
        email=row.email,
        createdAt=to_iso(row.created_at),
        connectedAt=to_iso(row.connected_at),
        endedAt=None if row.ended_at is None else to_iso(row.ended_at),
    )


def _to_spreadsheet(spreadsheet: Spreadsheet) -> GoogleSpreadsheet:
    return GoogleSpreadsheet(id=spreadsheet.id, name=spreadsheet.name)


@_google_handler
async def handle_sign_in(request: web.Request) -> web.StreamResponse:
    """POST /google/sign-in — return the address of Google's sign-in page."""
    state = request.app[_GOOGLE_STATE_KEY]
    settings = _require_settings(state)
    requester = _get_requester(request)
    body = parse_model(GoogleSignInRequest, await read_json(request))
    _enforce(
        state.sign_in_limit, requester.owner_id,
        "Too many Google sign-ins — try again later",
    )
    email = None
    if body.connectionId is not None:
        row = await asyncio.to_thread(
            state.connections.get_connection, requester.owner_id, body.connectionId,
        )
        email = row.email
    is_reconnect = body.purpose == "reconnect"
    now = time.monotonic()
    expires_at = int(time.time()) + SIGN_IN_LIFETIME_S
    oauth_state, pending = state.pending_sign_ins.start(
        requester, reconnected_id=body.connectionId if is_reconnect else None, now=now,
    )
    return json_response(GoogleSignInStarted(
        address=build_sign_in_address(
            settings.client,
            return_address=settings.return_address,
            state=oauth_state,
            code_challenge=build_code_challenge(pending.verifier),
            has_file_picker=not is_reconnect,
            email=email,
        ),
        expiresAt=to_iso(expires_at),
    ))


@_google_handler
async def handle_sign_in_complete(request: web.Request) -> web.StreamResponse:
    """POST /google/sign-in/complete — store the account that signed in."""
    state = request.app[_GOOGLE_STATE_KEY]
    settings = _require_settings(state)
    requester = _get_requester(request)
    owner_id = requester.owner_id
    body = parse_model(GoogleSignInComplete, await read_json(request))

    # No ``await`` from here to the start of the call: the ``state`` is used
    # up only when the call has its place, and by one request only.
    state.calls.refuse_if_full(owner_id)
    pending = state.pending_sign_ins.take(body.state, requester, now=time.monotonic())
    if pending is None:
        raise ApiError(400, SIGN_IN_NOT_VALID)
    code = SignInCode(
        code=body.code, verifier=pending.verifier,
        return_address=settings.return_address, began_at=pending.began_at,
    )
    if pending.reconnected_id is not None:
        row = await state.calls.start(
            owner_id, state.connections.reconnect_account, owner_id, code,
            connection_id=pending.reconnected_id,
        )
        return json_response(GoogleSignInResult(connection=_to_view(row), spreadsheet=None))
    if body.fileId is None:
        raise FileRefusedError("No Google Sheet was chosen. Start again and choose one")
    row, spreadsheet = await state.calls.start(
        owner_id, state.connections.connect_account, owner_id, code, file_id=body.fileId,
    )
    return json_response(GoogleSignInResult(
        connection=_to_view(row), spreadsheet=_to_spreadsheet(spreadsheet),
    ))


@_google_handler
async def handle_list_connections(request: web.Request) -> web.StreamResponse:
    """GET /google/connections — the caller's Google accounts, oldest first."""
    state = request.app[_GOOGLE_STATE_KEY]
    rows = await asyncio.to_thread(
        state.connections.list_connections, get_signed_in_owner_id(request),
    )
    return json_response(GoogleConnectionListResponse(
        connections=[_to_view(row) for row in rows],
    ))


def _log_failure_after_answer(call: asyncio.Future[None]) -> None:
    if not call.cancelled() and (error := call.exception()) is not None:
        log.error("Google disconnect failed after the row was deleted", exc_info=error)


@_google_handler
async def handle_disconnect(request: web.Request) -> web.StreamResponse:
    """DELETE /google/connections/{id} — disconnect a Google account.

    Answers as soon as the row is deleted, while Google may still be asked
    to end the access. Neither the answer nor its delay tells whether it was:
    that depends on whether another user connected the same account.
    """
    state = request.app[_GOOGLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    loop = asyncio.get_running_loop()
    deleted: asyncio.Future[None] = loop.create_future()
    call = state.calls.start(
        owner_id, state.connections.disconnect, owner_id, request.match_info["connection_id"],
        on_deleted=lambda: loop.call_soon_threadsafe(deleted.set_result, None),
    )
    await asyncio.wait({call, deleted}, return_when=asyncio.FIRST_COMPLETED)
    if deleted.done():
        call.add_done_callback(_log_failure_after_answer)
    else:
        # It ended without deleting: this raises why.
        await call
    return web.Response(status=204)


@_google_handler
async def handle_get_tabs(request: web.Request) -> web.StreamResponse:
    """POST /google/connections/{id}/sheets/get-tabs — the tabs of a spreadsheet.

    The file id is in the body: an address ends up in logs.
    """
    state = request.app[_GOOGLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    body = parse_model(GoogleTabsRequest, await read_json(request))
    _enforce(state.tab_list_limit, owner_id, "Too many requests — try again in a minute")
    spreadsheet, tabs = await state.calls.start(
        owner_id, state.connections.get_spreadsheet_tabs,
        owner_id, request.match_info["connection_id"], body.fileId,
    )
    return json_response(GoogleTabsResponse(
        spreadsheet=_to_spreadsheet(spreadsheet),
        tabs=[
            GoogleTab(
                id=tab.id, title=tab.title, isHidden=tab.is_hidden, isProtected=tab.is_protected,
            )
            for tab in tabs
        ],
    ))


def register_google_routes(
    app: web.Application,
    connections: GoogleConnections,
    settings: GoogleSignInSettings | None,
) -> None:
    """Register the endpoints and what they share on *app*.

    They exist without a Google client too: accounts connected earlier can
    still be listed and disconnected.
    """
    calls = GoogleCallQueue()
    app[_GOOGLE_STATE_KEY] = _GoogleState(
        connections=connections,
        settings=settings,
        pending_sign_ins=PendingSignIns(),
        calls=calls,
        sign_in_limit=AttemptLimit(MAX_SIGN_INS_PER_HOUR, 3600),
        tab_list_limit=AttemptLimit(MAX_TAB_LISTS_PER_MINUTE, 60),
    )

    async def close_calls(_: web.Application) -> None:
        calls.close()

    app.on_cleanup.append(close_calls)
    app.router.add_post(f"{_GOOGLE_PATH}/sign-in", handle_sign_in)
    app.router.add_post(f"{_GOOGLE_PATH}/sign-in/complete", handle_sign_in_complete)
    app.router.add_get(f"{_GOOGLE_PATH}/connections", handle_list_connections)
    app.router.add_delete(f"{_GOOGLE_PATH}/connections/{{connection_id}}", handle_disconnect)
    app.router.add_post(
        f"{_GOOGLE_PATH}/connections/{{connection_id}}/sheets/get-tabs", handle_get_tabs,
    )
