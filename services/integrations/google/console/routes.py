"""Console API — Google account endpoints.

    POST   /google/sign-in                              — start a sign-in: returns Google's address
    POST   /google/sign-in/complete                     — finish it with what Google returned
    GET    /google/connections                          — the caller's Google accounts and their notifiers
    DELETE /google/connections/{id}                     — disconnect one
    GET    /google/files                                — the files the caller's accounts gave RelayPort
    POST   /google/connections/{id}/files/get-sheets    — check a spreadsheet and list its sheets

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

from integrations.google.account_notifiers import (
    find_files_to_ask_for,
    list_notifiers_of_connection_if_readable,
    read_notifiers_by_connection,
    store_names_of_file,
)
from integrations.google.connections import GoogleConnections, SignInCode
from integrations.google.errors import FileRefusedError, GoogleNotConfiguredError
from integrations.google.oauth import build_code_challenge, build_sign_in_address
from relay_core.console.api import (
    CONSOLE_API_PREFIX,
    ApiError,
    Handler,
    enforce_limit,
    json_errors,
    json_response,
    no_store,
    parse_model,
    read_json,
    to_iso,
)
from relay_core.console.attempt_limit import AttemptLimit
from relay_core.console.auth.middleware import SESSION_REQUEST_KEY, get_signed_in_owner_id
from relay_core.console.google_calls import FILE_CHECK_LIMIT_MESSAGE, MAX_FILE_LISTS_PER_MINUTE
from relay_core.console.models import (
    GoogleConnectionListResponse,
    GoogleFileSheet,
    GoogleFileSheetsRequest,
    GoogleFileSheetsResponse,
    GoogleSignInComplete,
    GoogleSignInRequest,
    GoogleSignInStarted,
)
from relay_core.console.state import CONSOLE_STATE_KEY
from relay_core.console_db.connection import connect
from relay_core.console_db.google_connections import OwnedGoogleConnections
from relay_core.owner_id import OwnerId

from .completed_sign_ins import (
    complete_reconnection,
    complete_spreadsheet_choice,
    to_connection_view,
    to_spreadsheet_view,
)
from .error_mapping import SIGN_IN_NOT_VALID, google_errors_as_api_errors
from .file_list import list_files_of_accounts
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


@dataclass(frozen=True, slots=True)
class _GoogleState:
    """What the handlers below share, for one application."""

    connections: GoogleConnections
    # None when this deployment has no Google client.
    settings: GoogleSignInSettings | None
    pending_sign_ins: PendingSignIns
    # Both by owner.
    sign_in_limit: AttemptLimit
    file_list_limit: AttemptLimit


_GOOGLE_STATE_KEY: web.AppKey[_GoogleState] = web.AppKey("console_google")


def _google_handler(handler: Handler) -> Handler:
    """``json_errors``, the answers of Google's failures, and no caching."""

    @no_store
    @json_errors
    async def with_api_errors(request: web.Request) -> web.StreamResponse:
        with google_errors_as_api_errors():
            return await handler(request)

    return functools.wraps(handler)(with_api_errors)


def _require_settings(state: _GoogleState) -> GoogleSignInSettings:
    if state.settings is None:
        raise GoogleNotConfiguredError("no Google OAuth client is set")
    return state.settings


def _get_requester(request: web.Request) -> SignInRequester:
    return SignInRequester(
        owner_id=get_signed_in_owner_id(request),
        session_hash=hash_session_token(request[SESSION_REQUEST_KEY].token),
    )


def _list_connections_sync(owner_id: OwnerId) -> GoogleConnectionListResponse:
    """Read the owner's accounts and the notifiers of each. Blocking (SQLite).

    An open console asks for it every few seconds: both are read on one
    connection to the console db.
    """
    with connect() as conn:
        notifiers = read_notifiers_by_connection(conn, owner_id)
        rows = OwnedGoogleConnections(conn, owner_id).list_connections()
    return GoogleConnectionListResponse(connections=[
        to_connection_view(row, notifiers.get(row.id, [])) for row in rows
    ])


def _find_files_to_offer_sync(owner_id: OwnerId, connection_id: str) -> list[str]:
    """No file when the notifiers cannot be read: the account can still be repaired."""
    return find_files_to_ask_for(list_notifiers_of_connection_if_readable(
        owner_id, connection_id,
        consequence="the reconnection starts without offering their files",
    ))


@_google_handler
async def handle_sign_in(request: web.Request) -> web.StreamResponse:
    """POST /google/sign-in — return the address of Google's sign-in page.

    To reconnect an account, Google's window offers the files of its
    notifiers. Without any, or when they cannot be read, the user only signs in.
    """
    state = request.app[_GOOGLE_STATE_KEY]
    settings = _require_settings(state)
    requester = _get_requester(request)
    body = parse_model(GoogleSignInRequest, await read_json(request))
    enforce_limit(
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
    offered_file_ids: list[str] = []
    if is_reconnect and body.connectionId is not None:
        offered_file_ids = await asyncio.to_thread(
            _find_files_to_offer_sync, requester.owner_id, body.connectionId,
        )
    now = time.monotonic()
    expires_at = int(time.time()) + SIGN_IN_LIFETIME_S
    oauth_state, pending = state.pending_sign_ins.start(
        requester, reconnected_id=body.connectionId if is_reconnect else None, now=now,
    )
    return json_response(GoogleSignInStarted(
        attemptId=pending.attempt_id,
        address=build_sign_in_address(
            settings.client,
            return_address=settings.return_address,
            state=oauth_state,
            code_challenge=build_code_challenge(pending.verifier),
            has_file_picker=not is_reconnect or bool(offered_file_ids),
            offered_file_ids=offered_file_ids,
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
    request.app[CONSOLE_STATE_KEY].google_calls.refuse_if_full(owner_id)
    pending = state.pending_sign_ins.take(body.state, requester, now=time.monotonic())
    if pending is None:
        raise ApiError(400, SIGN_IN_NOT_VALID)
    code = SignInCode(
        code=body.code, verifier=pending.verifier,
        return_address=settings.return_address, began_at=pending.began_at,
    )
    if pending.reconnected_id is not None:
        return json_response(await request.app[CONSOLE_STATE_KEY].google_calls.start(
            owner_id, complete_reconnection, state.connections, owner_id, code,
            connection_id=pending.reconnected_id,
        ))
    if body.fileId is None:
        raise FileRefusedError("No Google Sheet was chosen. Start again and choose one")
    return json_response(await request.app[CONSOLE_STATE_KEY].google_calls.start(
        owner_id, complete_spreadsheet_choice, state.connections, owner_id, code,
        file_id=body.fileId,
    ))


@_google_handler
async def handle_list_connections(request: web.Request) -> web.StreamResponse:
    """GET /google/connections — the caller's Google accounts, oldest first.

    Each names the notifiers that write with it.
    """
    return json_response(await asyncio.to_thread(
        _list_connections_sync, get_signed_in_owner_id(request),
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
    call = request.app[CONSOLE_STATE_KEY].google_calls.start(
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
async def handle_list_files(request: web.Request) -> web.StreamResponse:
    """GET /google/files — the files the caller's accounts gave RelayPort, by account."""
    state = request.app[_GOOGLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    enforce_limit(state.file_list_limit, owner_id, FILE_CHECK_LIMIT_MESSAGE)
    return json_response(await request.app[CONSOLE_STATE_KEY].google_calls.start(
        owner_id, list_files_of_accounts, state.connections, owner_id,
    ))


@_google_handler
async def handle_get_sheets(request: web.Request) -> web.StreamResponse:
    """POST /google/connections/{id}/files/get-sheets — the sheets of a spreadsheet.

    The file id is in the body: an address ends up in logs.
    """
    state = request.app[_GOOGLE_STATE_KEY]
    owner_id = get_signed_in_owner_id(request)
    body = parse_model(GoogleFileSheetsRequest, await read_json(request))
    enforce_limit(
        request.app[CONSOLE_STATE_KEY].google_file_check_limit, owner_id, FILE_CHECK_LIMIT_MESSAGE,
    )
    spreadsheet, sheets = await request.app[CONSOLE_STATE_KEY].google_calls.start(
        owner_id, state.connections.get_file_sheets,
        owner_id, request.match_info["connection_id"], body.fileId,
    )
    # A file or a sheet that was renamed: the user's notifiers show its name.
    await asyncio.to_thread(
        store_names_of_file, owner_id, request.match_info["connection_id"], body.fileId,
        file_name=spreadsheet.name, sheet_names={sheet.id: sheet.title for sheet in sheets},
    )
    return json_response(GoogleFileSheetsResponse(
        spreadsheet=to_spreadsheet_view(spreadsheet),
        sheets=[
            GoogleFileSheet(
                id=sheet.id, title=sheet.title,
                isHidden=sheet.is_hidden, isProtected=sheet.is_protected,
            )
            for sheet in sheets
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
    app[_GOOGLE_STATE_KEY] = _GoogleState(
        connections=connections,
        settings=settings,
        pending_sign_ins=PendingSignIns(),
        sign_in_limit=AttemptLimit(MAX_SIGN_INS_PER_HOUR, 3600),
        file_list_limit=AttemptLimit(MAX_FILE_LISTS_PER_MINUTE, 60),
    )
    app.router.add_post(f"{_GOOGLE_PATH}/sign-in", handle_sign_in)
    app.router.add_post(f"{_GOOGLE_PATH}/sign-in/complete", handle_sign_in_complete)
    app.router.add_get(f"{_GOOGLE_PATH}/connections", handle_list_connections)
    app.router.add_get(f"{_GOOGLE_PATH}/files", handle_list_files)
    app.router.add_delete(f"{_GOOGLE_PATH}/connections/{{connection_id}}", handle_disconnect)
    app.router.add_post(
        f"{_GOOGLE_PATH}/connections/{{connection_id}}/files/get-sheets", handle_get_sheets,
    )
