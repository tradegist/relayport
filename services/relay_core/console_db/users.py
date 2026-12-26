"""Users — SQL of the ``users`` table.

Every function takes a connection that the caller opened with
``connection.connect()`` in the thread that uses it, and every write
commits. A password is stored as a hash only.

A user's id is what everything they own is keyed on (``owner_id``), which
is why the type lives here, with the console db, and not with the console's
sign-in code.
"""

import sqlite3
from dataclasses import dataclass
from typing import NewType

from relay_core.owner_id import OwnerId

# A user's permanent, random id. Its own type so that mypy rejects a notifier
# id, a relay id or a sign-in name where a user is expected.
UserId = NewType("UserId", str)


def owner_id_of_user(user_id: UserId) -> OwnerId:
    """Return the owner id of what *user_id* owns: the same value.

    The one place a user becomes an owner. Call it with a user id that was
    authenticated (a session's) or read from the users table, never with
    one taken from a request.
    """
    return OwnerId(user_id)


@dataclass(frozen=True, slots=True)
class UserRow:
    """One stored user, exactly as persisted. Times are epoch seconds."""

    id: UserId
    # What the user types to sign in, in lower case: ``CONSOLE_USER`` for
    # the admin.
    sign_in_name: str
    # Argon2id, see ``relay_core.console.auth.passwords``.
    password_hash: str
    is_admin: bool
    created_at: int
    password_changed_at: int
    # None until the first sign-in.
    last_sign_in_at: int | None


def create_users_table(conn: sqlite3.Connection) -> None:
    """Create the users table if it is missing. Does not commit."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        "  id TEXT PRIMARY KEY,"
        "  sign_in_name TEXT NOT NULL UNIQUE,"
        "  password_hash TEXT NOT NULL,"
        "  is_admin INTEGER NOT NULL,"
        "  created_at INTEGER NOT NULL,"
        "  password_changed_at INTEGER NOT NULL,"
        "  last_sign_in_at INTEGER"
        ")"
    )
    # There is one admin: a second row with is_admin = 1 is refused.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS users_single_admin"
        " ON users (is_admin) WHERE is_admin = 1"
    )


_USER_COLUMNS = (
    "id, sign_in_name, password_hash, is_admin, created_at,"
    " password_changed_at, last_sign_in_at"
)


def _to_user_row(raw: tuple[str, str, str, int, int, int, int | None]) -> UserRow:
    user_id, sign_in_name, password_hash, is_admin, created, changed, last_sign_in = raw
    return UserRow(
        id=UserId(user_id),
        sign_in_name=sign_in_name,
        password_hash=password_hash,
        is_admin=bool(is_admin),
        created_at=created,
        password_changed_at=changed,
        last_sign_in_at=last_sign_in,
    )


def get_user_by_sign_in_name(
    conn: sqlite3.Connection, sign_in_name: str,
) -> UserRow | None:
    """Find a user by sign-in name, which the caller has already lower-cased."""
    raw = conn.execute(
        f"SELECT {_USER_COLUMNS} FROM users WHERE sign_in_name = ?", (sign_in_name,),
    ).fetchone()
    return None if raw is None else _to_user_row(raw)


def get_admin(conn: sqlite3.Connection) -> UserRow | None:
    raw = conn.execute(
        f"SELECT {_USER_COLUMNS} FROM users WHERE is_admin = 1",
    ).fetchone()
    return None if raw is None else _to_user_row(raw)


def save_admin(
    conn: sqlite3.Connection,
    *,
    id_if_new: UserId,
    sign_in_name: str,
    password_hash: str,
    is_password_changed: bool,
    now: int,
) -> UserId:
    """Create the admin, or update its sign-in name and password hash.

    One transaction, taken with ``BEGIN IMMEDIATE`` so that two processes
    starting together cannot both find no admin and insert one each. The
    admin keeps its id for good: *id_if_new* is used only when there is no
    admin yet. With *is_password_changed*, the admin's sessions are deleted
    in the same transaction, so none issued under the old password outlives
    it.

    Returns the admin's id.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute("SELECT id FROM users WHERE is_admin = 1").fetchone()
        if existing is None:
            admin_id = id_if_new
            conn.execute(
                f"INSERT INTO users ({_USER_COLUMNS}) VALUES (?, ?, ?, 1, ?, ?, NULL)",
                (admin_id, sign_in_name, password_hash, now, now),
            )
        else:
            admin_id = UserId(existing[0])
            conn.execute(
                "UPDATE users SET sign_in_name = ?, password_hash = ? WHERE id = ?",
                (sign_in_name, password_hash, admin_id),
            )
            if is_password_changed:
                conn.execute(
                    "UPDATE users SET password_changed_at = ? WHERE id = ?",
                    (now, admin_id),
                )
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (admin_id,))
    except Exception:
        conn.rollback()
        raise
    conn.commit()
    return admin_id
