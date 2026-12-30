"""The rules of a connected Google account: connect, refresh, disconnect.

One ``GoogleConnections`` serves the whole process: the console's routes and
the weekly refresh share its locks, so they never work on the same Google
account at the same time.

* Refreshing a token, storing a sign-in and disconnecting take the lock of
  the Google account, whoever owns the connection.
* A grant is revoked only when its last connection is deleted. A
  revocation ends every token RelayPort holds for that Google account,
  those of other users included.
* A sign-in that began before a revocation ended is not stored: the
  revocation may have ended its tokens.
* A token replaced by a newer one is dropped, never revoked, for the same
  reason. So is the token of a sign-in that is refused.

Access tokens are in memory only. Everything here blocks (SQLite, HTTP):
call it from a worker thread. Logs name a connection by its id only.
"""

import contextlib
import logging
import secrets
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TypeVar

from relay_core.alerter import send_alert
from relay_core.console_db.connection import connect
from relay_core.console_db.google_connections import (
    GoogleConnectionRow,
    OwnedGoogleConnections,
    SignedInAccount,
    hash_google_account_id,
)
from relay_core.owner_id import OwnerId

from .account_locks import AccountLocks
from .drive import Spreadsheet, check_spreadsheet, get_account
from .errors import (
    AccessTokenRefusedError,
    ConnectionEndedError,
    ConnectionNotFoundError,
    GoogleClientRefusedError,
    GoogleNotConfiguredError,
    GoogleUnavailableError,
    GrantRefusedError,
    SignInOverlapsDisconnectError,
    WrongAccountError,
)
from .oauth import AccessToken, SignInTokens, exchange_code, refresh_access_token, revoke_grant
from .settings import GoogleClient
from .sheets import SheetTab, check_tab, list_tabs
from .time_limit import TimeLimit

log = logging.getLogger("google.connections")

MAX_CONNECTIONS_PER_OWNER = 3

# How long before its end an access token is no longer used.
_EXPIRY_MARGIN_S = 300

# How long the end of a revocation is remembered: longer than a sign-in can
# take (``console.google.pending_sign_ins``).
_REVOCATION_MEMORY_S = 3600

# Each request then has its own deadline only.
_NO_LIMIT = TimeLimit(None)

_ResultT = TypeVar("_ResultT")


@dataclass(frozen=True, slots=True)
class SignInCode:
    """What Google's return and the pending sign-in hold together."""

    code: str = field(repr=False)
    verifier: str = field(repr=False)
    return_address: str
    # ``time.monotonic()`` when the user was sent to Google.
    began_at: float


@dataclass(frozen=True, slots=True)
class _CachedAccessToken:
    value: str = field(repr=False)
    # ``time.monotonic()`` from which it is no longer used.
    usable_until: float


@contextlib.contextmanager
def _telling_host_about_refused_client() -> Iterator[None]:
    """Email the host when Google refuses the deployment's client.

    Around a whole operation, so that no lock is held while the email is sent.
    """
    try:
        yield
    except GoogleClientRefusedError as exc:
        log.error("Google refuses this deployment's OAuth client or project: %s", exc)
        send_alert(
            subject="[relayport] Google refuses this deployment's OAuth client",
            body=(
                f"Google's answer: {exc}\n"
                "\n"
                "No user can connect or use a Google account until this is fixed. Check "
                "GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET, that the client "
                "still exists in Google Cloud and lists the console's return address, and "
                "that the Google Drive, Google Sheets and Google Picker APIs are enabled "
                "in its project.\n"
            ),
            key="google-client-refused",
        )
        raise


class GoogleConnections:
    """Every operation on the connected Google accounts of this deployment."""

    def __init__(
        self,
        client: GoogleClient | None,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        # None when the host set no Google client: accounts can then still be
        # listed and disconnected.
        self._client = client
        self._clock = clock
        self._monotonic = monotonic
        self._locks = AccountLocks()
        # When the last revocation of an account ended, by its hash.
        self._revocation_ends: dict[str, float] = {}
        self._access_tokens: dict[tuple[OwnerId, str], _CachedAccessToken] = {}

    def require_client(self) -> GoogleClient:
        """Return the OAuth client.

        Raises:
            GoogleNotConfiguredError: When this deployment has none.
        """
        if self._client is None:
            raise GoogleNotConfiguredError("no Google OAuth client is set")
        return self._client

    # Reading

    def list_connections(self, owner_id: OwnerId) -> list[GoogleConnectionRow]:
        with connect() as conn:
            return OwnedGoogleConnections(conn, owner_id).list_connections()

    def get_connection(self, owner_id: OwnerId, connection_id: str) -> GoogleConnectionRow:
        """Return one of the owner's connections.

        Raises:
            ConnectionNotFoundError: When the owner has none with that id.
        """
        with connect() as conn:
            row = OwnedGoogleConnections(conn, owner_id).get_connection(connection_id)
        if row is None:
            raise ConnectionNotFoundError("no such connection")
        return row

    # Signing in

    def connect_account(
        self, owner_id: OwnerId, sign_in: SignInCode, *, file_id: str,
    ) -> tuple[GoogleConnectionRow, Spreadsheet]:
        """Finish a sign-in in which the user picked a spreadsheet.

        The account's connection is created, or gets the new token. Nothing
        is stored when anything is refused.

        Raises:
            GrantRefusedError, ScopeNotGrantedError, FileRefusedError,
            SignInOverlapsDisconnectError, TooManyGoogleConnectionsError,
            GoogleNotConfiguredError, GoogleClientRefusedError,
            GoogleUnavailableError: See ``errors``.
        """
        with _telling_host_about_refused_client():
            tokens, account = self._exchange(sign_in)
            with _new_token_is_accepted():
                spreadsheet = check_spreadsheet(tokens.access_token.value, file_id)
            with self._hold_for_sign_in(account, sign_in), connect() as conn:
                connections = OwnedGoogleConnections(conn, owner_id)
                now = int(self._clock())
                connection_id = connections.save_connection(
                    account, id_if_new=secrets.token_hex(16),
                    max_connections=MAX_CONNECTIONS_PER_OWNER, now=now,
                )
                self._keep_access_token(owner_id, connection_id, tokens.access_token)
                row = connections.get_connection(connection_id)
        if row is None:
            raise ConnectionNotFoundError("the connection was deleted")
        log.info("Google connection %s: connected", row.id)
        return row, spreadsheet

    def reconnect_account(
        self, owner_id: OwnerId, sign_in: SignInCode, *, connection_id: str,
    ) -> GoogleConnectionRow:
        """Finish a sign-in that repairs a connection.

        Raises:
            WrongAccountError: When the user signed in with another account.
            ConnectionNotFoundError: When it was disconnected meanwhile.
            Others: As ``connect_account``.
        """
        with _telling_host_about_refused_client():
            tokens, account = self._exchange(sign_in)
            with self._hold_for_sign_in(account, sign_in), connect() as conn:
                connections = OwnedGoogleConnections(conn, owner_id)
                stored_hash = connections.find_account_hash(connection_id)
                if stored_hash is None:
                    raise ConnectionNotFoundError("the connection was deleted")
                if not connections.renew_connection(
                    connection_id, account, now=int(self._clock()),
                ):
                    raise WrongAccountError("signed in with another Google account")
                self._keep_access_token(owner_id, connection_id, tokens.access_token)
                row = connections.get_connection(connection_id)
        if row is None:
            raise ConnectionNotFoundError("the connection was deleted")
        log.info("Google connection %s: reconnected", row.id)
        return row

    def _exchange(self, sign_in: SignInCode) -> tuple[SignInTokens, SignedInAccount]:
        tokens = exchange_code(
            self.require_client(), code=sign_in.code, verifier=sign_in.verifier,
            return_address=sign_in.return_address,
        )
        with _new_token_is_accepted():
            account = get_account(tokens.access_token.value)
        return tokens, SignedInAccount(
            google_account_id=account.id, email=account.email,
            refresh_token=tokens.refresh_token,
        )

    @contextlib.contextmanager
    def _hold_for_sign_in(
        self, account: SignedInAccount, sign_in: SignInCode,
    ) -> Iterator[None]:
        """Hold the account's lock, and refuse a sign-in a revocation overlapped."""
        account_hash = hash_google_account_id(account.google_account_id)
        with self._locks.hold(account_hash):
            revocation_end = self._revocation_ends.get(account_hash)
            if revocation_end is not None and revocation_end >= sign_in.began_at:
                raise SignInOverlapsDisconnectError("disconnected during the sign-in")
            yield

    # Using a connection

    def _keep_access_token(
        self, owner_id: OwnerId, connection_id: str, token: AccessToken,
    ) -> None:
        self._access_tokens[owner_id, connection_id] = _CachedAccessToken(
            token.value, self._monotonic() + token.expires_in_s - _EXPIRY_MARGIN_S,
        )

    def _find_kept_access_token(
        self, owner_id: OwnerId, connection_id: str, refused: str | None,
    ) -> str | None:
        kept = self._access_tokens.get((owner_id, connection_id))
        if kept is None or kept.value == refused or kept.usable_until <= self._monotonic():
            return None
        return kept.value

    def get_access_token(
        self, owner_id: OwnerId, connection_id: str, *, refused: str | None = None,
    ) -> str:
        """Return an access token that works, from memory or from Google.

        *refused* is one Google no longer accepts, so that another is asked for.

        Raises:
            ConnectionNotFoundError, ConnectionEndedError,
            GoogleNotConfiguredError, GoogleClientRefusedError,
            GoogleUnavailableError: See ``errors``.
        """
        with _telling_host_about_refused_client():
            return self._find_or_get_access_token(owner_id, connection_id, refused=refused)

    def drop_access_token(self, owner_id: OwnerId, connection_id: str, refused: str) -> None:
        """Forget *refused*, which Google no longer accepts, so that another is asked for."""
        kept = self._access_tokens.get((owner_id, connection_id))
        if kept is not None and kept.value == refused:
            # One that is stored right here is lost with it: one more is asked for.
            self._access_tokens.pop((owner_id, connection_id), None)

    def _find_or_get_access_token(
        self,
        owner_id: OwnerId,
        connection_id: str,
        *,
        refused: str | None = None,
        limit: TimeLimit = _NO_LIMIT,
    ) -> str:
        self.require_client()
        row = self._get_working_connection(owner_id, connection_id)
        kept = self._find_kept_access_token(owner_id, connection_id, refused)
        if kept is not None:
            return kept
        with self._locks.hold(row.google_account_hash, wait_limit_s=limit.left_s()):
            # Another caller may have refreshed it while this one waited.
            kept = self._find_kept_access_token(owner_id, connection_id, refused)
            return kept or self._refresh(owner_id, connection_id, limit=limit)

    def _get_working_connection(
        self, owner_id: OwnerId, connection_id: str,
    ) -> GoogleConnectionRow:
        row = self.get_connection(owner_id, connection_id)
        if row.ended_at is not None:
            raise ConnectionEndedError("the connection has ended")
        return row

    def _refresh(
        self, owner_id: OwnerId, connection_id: str, *, limit: TimeLimit = _NO_LIMIT,
    ) -> str:
        """Get a new access token from Google. The caller holds the account's lock.

        The db is closed while Google is asked.
        """
        self._get_working_connection(owner_id, connection_id)
        with connect() as conn:
            stored = OwnedGoogleConnections(conn, owner_id).get_refresh_token(connection_id)
        if stored is None:
            raise ConnectionNotFoundError("no such connection")
        try:
            token = refresh_access_token(
                self.require_client(), stored.value, deadline_s=limit.request_deadline_s(),
            )
        except GrantRefusedError as exc:
            self._access_tokens.pop((owner_id, connection_id), None)
            with connect() as conn:
                has_ended = OwnedGoogleConnections(conn, owner_id).record_ended(
                    connection_id, stored, now=int(self._clock()),
                )
            if not has_ended:
                # Replaced by a sign-in in another process of this deployment.
                raise GoogleUnavailableError("the token was replaced meanwhile") from None
            log.warning("Google connection %s: ended by Google (%s)", connection_id, exc)
            raise ConnectionEndedError("the connection has ended") from None
        self._keep_access_token(owner_id, connection_id, token)
        with connect() as conn:
            OwnedGoogleConnections(conn, owner_id).record_refreshed(
                connection_id, now=int(self._clock()),
            )
        return token.value

    def _call_with_access_token(
        self,
        owner_id: OwnerId,
        connection_id: str,
        call: Callable[[str], _ResultT],
        *,
        limit: TimeLimit = _NO_LIMIT,
    ) -> _ResultT:
        """Run *call* with an access token, once more if Google refuses the first."""
        access_token = self._find_or_get_access_token(owner_id, connection_id, limit=limit)
        try:
            return call(access_token)
        except AccessTokenRefusedError:
            log.info("Google connection %s: access token refused, refreshing", connection_id)
        access_token = self._find_or_get_access_token(
            owner_id, connection_id, refused=access_token, limit=limit,
        )
        with _new_token_is_accepted():
            return call(access_token)

    def get_spreadsheet_tabs(
        self, owner_id: OwnerId, connection_id: str, file_id: str,
    ) -> tuple[Spreadsheet, list[SheetTab]]:
        """Check a spreadsheet and return its tabs.

        Raises:
            FileRefusedError: When it cannot be written to. It tells the user why.
            Others: As ``get_access_token``.
        """
        def check_and_list(access_token: str) -> tuple[Spreadsheet, list[SheetTab]]:
            spreadsheet = check_spreadsheet(access_token, file_id)
            return spreadsheet, list_tabs(access_token, file_id)

        with _telling_host_about_refused_client():
            return self._call_with_access_token(owner_id, connection_id, check_and_list)

    def check_tab_to_write(
        self, owner_id: OwnerId, connection_id: str, file_id: str, tab_id: int,
    ) -> tuple[Spreadsheet, SheetTab]:
        """Check that rows can be added to a tab. Raises as ``get_spreadsheet_tabs``."""
        def check(access_token: str) -> tuple[Spreadsheet, SheetTab]:
            spreadsheet = check_spreadsheet(access_token, file_id)
            return spreadsheet, check_tab(access_token, file_id, tab_id)

        with _telling_host_about_refused_client():
            return self._call_with_access_token(owner_id, connection_id, check)

    def check_file_to_write(
        self, owner_id: OwnerId, connection_id: str, file_id: str, *, limit: TimeLimit,
    ) -> str:
        """Check a spreadsheet, and return the access token that Google accepted for it.

        Raises as ``get_spreadsheet_tabs``.
        """
        def check(access_token: str) -> str:
            check_spreadsheet(access_token, file_id, deadline_s=limit.request_deadline_s())
            return access_token

        with _telling_host_about_refused_client():
            return self._call_with_access_token(owner_id, connection_id, check, limit=limit)

    def refresh_if_quiet(
        self, owner_id: OwnerId, connection_id: str, *, refreshed_before: int,
    ) -> bool:
        """Refresh a connection that was not used since *refreshed_before*.

        Returns False when it was used meanwhile. Raises as ``get_access_token``.
        """
        with _telling_host_about_refused_client():
            account_hash = self.get_connection(owner_id, connection_id).google_account_hash
            with self._locks.hold(account_hash):
                row = self._get_working_connection(owner_id, connection_id)
                if row.refreshed_at >= refreshed_before:
                    return False
                self._refresh(owner_id, connection_id)
                return True

    # Disconnecting

    def disconnect(
        self, owner_id: OwnerId, connection_id: str,
        *, on_deleted: Callable[[], object] = lambda: None,
    ) -> None:
        """Delete a connection, and end RelayPort's access at Google if it was the last.

        *on_deleted* is called as soon as the row is gone, before Google is
        told. A revocation that fails is logged: the token is gone, and the
        user can remove RelayPort in their Google account.

        Raises:
            ConnectionNotFoundError: When the owner has none with that id.
        """
        with connect() as conn:
            account_hash = OwnedGoogleConnections(conn, owner_id).find_account_hash(connection_id)
        if account_hash is None:
            raise ConnectionNotFoundError("no such connection")
        with self._locks.hold(account_hash):
            with connect() as conn:
                deleted = OwnedGoogleConnections(conn, owner_id).delete_connection(connection_id)
            if deleted is None:
                raise ConnectionNotFoundError("no such connection")
            self._access_tokens.pop((owner_id, connection_id), None)
            log.info("Google connection %s: disconnected", connection_id)
            on_deleted()
            if deleted.is_account_still_connected:
                return
            if deleted.refresh_token is None:
                log.warning(
                    "Google connection %s: its token cannot be read, so access was not "
                    "ended at Google", connection_id,
                )
                return
            self._revoke(connection_id, account_hash, deleted.refresh_token)

    def _revoke(self, connection_id: str, account_hash: str, refresh_token: str) -> None:
        """Revoke a grant. The caller holds the account's lock."""
        try:
            revoke_grant(refresh_token)
        except GoogleUnavailableError as exc:
            # No answer does not mean that Google did nothing.
            log.warning(
                "Google connection %s: access may not be ended at Google (%s)",
                connection_id, exc,
            )
        finally:
            now = self._monotonic()
            self._forget_old_revocations(now)
            self._revocation_ends[account_hash] = now

    def _forget_old_revocations(self, now: float) -> None:
        # Copied first: another account's revocation can end at the same time.
        for account_hash, ended_at in list(self._revocation_ends.items()):
            if ended_at < now - _REVOCATION_MEMORY_S:
                self._revocation_ends.pop(account_hash, None)


@contextlib.contextmanager
def _new_token_is_accepted() -> Iterator[None]:
    """A token Google has just given and refuses is a problem of Google's."""
    try:
        yield
    except AccessTokenRefusedError as exc:
        raise GoogleUnavailableError(f"a new access token is refused ({exc})") from None
