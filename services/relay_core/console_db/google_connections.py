"""Google accounts that users connected — SQL of the ``google_connections`` table.

One row per user and Google account. It belongs to one owner, and is read
and written through ``OwnedGoogleConnections``, which puts that owner in
every statement: another owner's connection is not found, exactly like one
that does not exist.

The refresh token, the email address and Google's id of the account are
stored encrypted. An encrypted value differs each time it is written, so a
keyed hash of the id finds the same account again. Times are epoch seconds.

What a connection may do, and when, is in ``integrations.google.connections``.
"""

import hashlib
import hmac
import sqlite3
from dataclasses import dataclass, field
from typing import Literal, get_args

from relay_core.encryption.keys import EncryptionKey, EncryptionKeys
from relay_core.encryption.loaded_key import get_loaded_key
from relay_core.encryption.stored_value import (
    StoredValueError,
    StoredValuePlace,
    decrypt_value,
    encrypt_value,
)
from relay_core.owner_id import OwnerId

from .notifiers import StoreCorruptError

GOOGLE_CONNECTIONS_TABLE = "google_connections"

# The columns of a connection that are stored encrypted.
EncryptedColumn = Literal["google_account_id", "email", "refresh_token"]
ENCRYPTED_COLUMNS: tuple[EncryptedColumn, ...] = get_args(EncryptedColumn)


class TooManyGoogleConnectionsError(Exception):
    """The owner already has as many Google accounts as allowed."""


class OwnerNotFoundError(Exception):
    """The user was deleted. Nothing is stored for them."""


@dataclass(frozen=True, slots=True)
class GoogleConnectionRow:
    """One stored connection, without its refresh token."""

    id: str
    owner_id: OwnerId
    google_account_hash: str = field(repr=False)
    email: str = field(repr=False)
    created_at: int
    # The last sign-in.
    connected_at: int
    # The last time Google accepted the refresh token.
    refreshed_at: int
    # When Google refused it. None while the connection works.
    ended_at: int | None


@dataclass(frozen=True, slots=True)
class StoredRefreshToken:
    value: str = field(repr=False)
    # As stored. It differs for every write, so it tells whether the token
    # was replaced since.
    encrypted: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class SignedInAccount:
    """What a completed sign-in stores."""

    google_account_id: str = field(repr=False)
    email: str = field(repr=False)
    refresh_token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class DeletedGoogleConnection:
    # None when the stored one cannot be read.
    refresh_token: str | None = field(repr=False)
    # Whether another owner connected the same Google account.
    is_account_still_connected: bool


def google_connection_value_place(
    column: EncryptedColumn, owner_id: OwnerId, connection_id: str,
) -> StoredValuePlace:
    """Where one encrypted value of a connection is stored."""
    return StoredValuePlace(
        table=GOOGLE_CONNECTIONS_TABLE, column=column, owner_id=owner_id,
        row_key=(connection_id,),
    )


def hash_google_account_id(google_account_id: str, key: EncryptionKey | None = None) -> str:
    """Return the keyed hash that stands for a Google account, with the key in use."""
    return hmac.new(
        (key or get_loaded_key()).google_account_key,
        google_account_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def create_google_connections_table(conn: sqlite3.Connection) -> None:
    """Create the google_connections table if it is missing. Does not commit."""
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {GOOGLE_CONNECTIONS_TABLE} ("
        "  id TEXT PRIMARY KEY,"
        "  owner_id TEXT NOT NULL,"
        "  google_account_hash TEXT NOT NULL,"
        "  google_account_id TEXT NOT NULL,"
        "  email TEXT NOT NULL,"
        "  refresh_token TEXT NOT NULL,"
        "  created_at INTEGER NOT NULL,"
        "  connected_at INTEGER NOT NULL,"
        "  refreshed_at INTEGER NOT NULL,"
        "  ended_at INTEGER"
        ")"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS google_connections_by_owner_and_account"
        f" ON {GOOGLE_CONNECTIONS_TABLE} (owner_id, google_account_hash)"
    )
    # For "does another owner have this account".
    conn.execute(
        "CREATE INDEX IF NOT EXISTS google_connections_by_account"
        f" ON {GOOGLE_CONNECTIONS_TABLE} (google_account_hash)"
    )


_READ_COLUMNS = (
    "id, google_account_hash, email, created_at, connected_at, refreshed_at, ended_at"
)


class OwnedGoogleConnections:
    """The Google connections of one owner.

    Every statement names ``owner_id``, bound to the owner given here.
    """

    def __init__(self, conn: sqlite3.Connection, owner_id: OwnerId) -> None:
        self._conn = conn
        self._owner_id = owner_id
        self._key = get_loaded_key()

    def _encrypt(self, column: EncryptedColumn, connection_id: str, value: str) -> str:
        return encrypt_value(
            value, google_connection_value_place(column, self._owner_id, connection_id),
            self._key,
        )

    def _decrypt(self, column: EncryptedColumn, connection_id: str, stored: str) -> str:
        try:
            return decrypt_value(
                stored, google_connection_value_place(column, self._owner_id, connection_id),
                EncryptionKeys(self._key),
            )
        except StoredValueError as exc:
            raise StoreCorruptError(
                f"Google connection {connection_id}: stored {column} cannot be read: {exc}"
            ) from None

    def _to_row(
        self, raw: tuple[str, str, str, int, int, int, int | None],
    ) -> GoogleConnectionRow:
        connection_id, account_hash, email, created, connected, refreshed, ended = raw
        return GoogleConnectionRow(
            id=connection_id,
            owner_id=self._owner_id,
            google_account_hash=account_hash,
            email=self._decrypt("email", connection_id, email),
            created_at=created,
            connected_at=connected,
            refreshed_at=refreshed,
            ended_at=ended,
        )

    def list_connections(self) -> list[GoogleConnectionRow]:
        """Return the owner's connections, oldest first."""
        cursor = self._conn.execute(
            f"SELECT {_READ_COLUMNS} FROM google_connections WHERE owner_id = ?"
            " ORDER BY created_at, rowid",
            (self._owner_id,),
        )
        return [self._to_row(raw) for raw in cursor]

    def get_connection(self, connection_id: str) -> GoogleConnectionRow | None:
        """Return one of the owner's connections, or None.

        None for an id that does not exist and for another owner's alike.
        """
        raw = self._conn.execute(
            f"SELECT {_READ_COLUMNS} FROM google_connections WHERE id = ? AND owner_id = ?",
            (connection_id, self._owner_id),
        ).fetchone()
        return None if raw is None else self._to_row(raw)

    def find_account_hash(self, connection_id: str) -> str | None:
        """Return the hash of a connection's Google account. Decrypts nothing."""
        raw = self._conn.execute(
            "SELECT google_account_hash FROM google_connections WHERE id = ? AND owner_id = ?",
            (connection_id, self._owner_id),
        ).fetchone()
        return None if raw is None else str(raw[0])

    def get_refresh_token(self, connection_id: str) -> StoredRefreshToken | None:
        raw = self._conn.execute(
            "SELECT refresh_token FROM google_connections WHERE id = ? AND owner_id = ?",
            (connection_id, self._owner_id),
        ).fetchone()
        if raw is None:
            return None
        return StoredRefreshToken(
            value=self._decrypt("refresh_token", connection_id, raw[0]), encrypted=raw[0],
        )

    def save_connection(
        self, account: SignedInAccount, *, id_if_new: str, max_connections: int, now: int,
    ) -> str:
        """Store a sign-in: on the connection of that account, or as a new one.

        One transaction, so that two sign-ins ending together cannot both
        take the last place. Returns the connection's id.

        Raises:
            TooManyGoogleConnectionsError: When it would be one too many.
            OwnerNotFoundError: When the user no longer exists.
        """
        account_hash = hash_google_account_id(account.google_account_id, self._key)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self._conn.execute(
                "SELECT id FROM google_connections"
                " WHERE owner_id = ? AND google_account_hash = ?",
                (self._owner_id, account_hash),
            ).fetchone()
            if existing is not None:
                connection_id = str(existing[0])
                self._update_sign_in(connection_id, account, account_hash, now=now)
            else:
                connection_id = id_if_new
                self._insert(
                    connection_id, account, account_hash,
                    max_connections=max_connections, now=now,
                )
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.commit()
        return connection_id

    def _insert(
        self, connection_id: str, account: SignedInAccount, account_hash: str,
        *, max_connections: int, now: int,
    ) -> None:
        (count,) = self._conn.execute(
            "SELECT COUNT(*) FROM google_connections WHERE owner_id = ?", (self._owner_id,),
        ).fetchone()
        if count >= max_connections:
            raise TooManyGoogleConnectionsError
        # Reading the owner from ``users`` is the check that they exist.
        cursor = self._conn.execute(
            "INSERT INTO google_connections (owner_id, id, google_account_hash,"
            " google_account_id, email, refresh_token, created_at, connected_at, refreshed_at)"
            " SELECT id, ?, ?, ?, ?, ?, ?, ?, ? FROM users WHERE id = ?",
            (
                connection_id, account_hash,
                self._encrypt("google_account_id", connection_id, account.google_account_id),
                self._encrypt("email", connection_id, account.email),
                self._encrypt("refresh_token", connection_id, account.refresh_token),
                now, now, now, self._owner_id,
            ),
        )
        if cursor.rowcount == 0:
            raise OwnerNotFoundError

    def _update_sign_in(
        self, connection_id: str, account: SignedInAccount, account_hash: str, *, now: int,
    ) -> bool:
        cursor = self._conn.execute(
            "UPDATE google_connections SET email = ?, refresh_token = ?, connected_at = ?,"
            " refreshed_at = ?, ended_at = NULL"
            " WHERE id = ? AND owner_id = ? AND google_account_hash = ?",
            (
                self._encrypt("email", connection_id, account.email),
                self._encrypt("refresh_token", connection_id, account.refresh_token),
                now, now, connection_id, self._owner_id, account_hash,
            ),
        )
        return cursor.rowcount > 0

    def renew_connection(
        self, connection_id: str, account: SignedInAccount, *, now: int,
    ) -> bool:
        """Store a new sign-in of the same Google account on a connection.

        Returns False, and writes nothing, when the connection is gone or
        is of another account.
        """
        is_renewed = self._update_sign_in(
            connection_id, account,
            hash_google_account_id(account.google_account_id, self._key), now=now,
        )
        self._conn.commit()
        return is_renewed

    def record_refreshed(self, connection_id: str, *, now: int) -> None:
        self._conn.execute(
            "UPDATE google_connections SET refreshed_at = ? WHERE id = ? AND owner_id = ?",
            (now, connection_id, self._owner_id),
        )
        self._conn.commit()

    def record_ended(
        self, connection_id: str, refused_token: StoredRefreshToken, *, now: int,
    ) -> bool:
        """Mark a connection as ended, if its token is still the refused one.

        Returns False, and writes nothing, when the token was replaced since.
        """
        cursor = self._conn.execute(
            "UPDATE google_connections SET ended_at = ?"
            " WHERE id = ? AND owner_id = ? AND refresh_token = ? AND ended_at IS NULL",
            (now, connection_id, self._owner_id, refused_token.encrypted),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def delete_connection(self, connection_id: str) -> DeletedGoogleConnection | None:
        """Delete a connection. Returns None if the owner has none with that id.

        The answer to "is the account still connected" comes from the same
        transaction: of two owners disconnecting it together, exactly one is
        told that it was the last.
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            raw = self._conn.execute(
                "SELECT google_account_hash, refresh_token FROM google_connections"
                " WHERE id = ? AND owner_id = ?",
                (connection_id, self._owner_id),
            ).fetchone()
            if raw is None:
                self._conn.rollback()
                return None
            self._conn.execute(
                "DELETE FROM google_connections WHERE id = ? AND owner_id = ?",
                (connection_id, self._owner_id),
            )
            # The one statement about other owners' rows. It answers yes or no.
            (is_still_connected,) = self._conn.execute(
                "SELECT EXISTS (SELECT 1 FROM google_connections"
                " WHERE google_account_hash = ? AND owner_id != ?)",
                (raw[0], self._owner_id),
            ).fetchone()
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.commit()
        try:
            refresh_token = self._decrypt("refresh_token", connection_id, raw[1])
        except StoreCorruptError:
            refresh_token = None
        return DeletedGoogleConnection(
            refresh_token=refresh_token,
            is_account_still_connected=bool(is_still_connected),
        )
