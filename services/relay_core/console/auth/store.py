"""Users and their sessions — SQLite persistence.

Tables ``users`` and ``sessions`` of the config store file (see
``relay_core.console.db``). Every function takes a connection that the
caller opened with ``db.connect()`` in the thread that uses it, and every
write commits.

Passwords and session tokens are stored as hashes only.
"""

import contextlib
import sqlite3
from dataclasses import dataclass
from typing import NewType

# A user's permanent, random id. Its own type so that mypy rejects a notifier
# id, a relay id or a sign-in name where a user is expected.
UserId = NewType("UserId", str)


@dataclass(frozen=True, slots=True)
class UserRow:
    """One stored user, exactly as persisted. Times are epoch seconds."""

    id: UserId
    # What the user types to sign in, in lower case: ``CONSOLE_USER`` for
    # the admin.
    sign_in_name: str
    # Argon2id, see ``passwords``.
    password_hash: str
    is_admin: bool
    created_at: int
    password_changed_at: int
    # None until the first sign-in.
    last_sign_in_at: int | None


@dataclass(frozen=True, slots=True)
class SessionRow:
    token_hash: str
    user_id: UserId
    expires_at: int


def create_auth_tables(conn: sqlite3.Connection) -> None:
    """Create the users and sessions tables if they are missing. Does not commit.

    Called on every connection open (``db.init_db``), so it must stay cheap:
    each statement is a no-op once its table or index exists.
    """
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
    # Before users existed, sessions were keyed on a fingerprint of the one
    # shared password. Those rows belong to no user, so the table is dropped
    # and everyone signs in again once. Gated on a read-only PRAGMA so that
    # the steady state writes nothing; the suppress covers two connections
    # that both find the old table on the first start after the upgrade.
    session_columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    if "password_fp" in session_columns:
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("DROP TABLE sessions")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sessions ("
        "  token_hash TEXT PRIMARY KEY,"
        "  user_id TEXT NOT NULL,"
        "  created_at INTEGER NOT NULL,"
        "  expires_at INTEGER NOT NULL"
        ")"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS sessions_by_user ON sessions (user_id)")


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


def insert_session_if_password_unchanged(
    conn: sqlite3.Connection,
    *,
    token_hash: str,
    user_id: UserId,
    password_hash: str,
    created_at: int,
    expires_at: int,
) -> bool:
    """Store a session for a user whose password was just checked.

    The insert is the check: it writes the row only while the user still
    exists with *password_hash*, the hash the password was verified against.
    A sign-in that overlaps a password change therefore cannot leave a
    session issued under the old password. Also records the sign-in time.

    Returns False (and writes nothing) when the user is gone or the password
    changed.
    """
    try:
        cursor = conn.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at)"
            " SELECT ?, id, ?, ? FROM users WHERE id = ? AND password_hash = ?",
            (token_hash, created_at, expires_at, user_id, password_hash),
        )
        if cursor.rowcount == 0:
            conn.rollback()
            return False
        conn.execute(
            "UPDATE users SET last_sign_in_at = ? WHERE id = ?", (created_at, user_id),
        )
    except Exception:
        conn.rollback()
        raise
    conn.commit()
    return True


def get_session(conn: sqlite3.Connection, token_hash: str) -> SessionRow | None:
    """Find a session whose user still exists.

    The join is what ends a deleted user's sessions: a session row left
    behind without its user is never returned.
    """
    raw = conn.execute(
        "SELECT s.token_hash, s.user_id, s.expires_at FROM sessions AS s"
        " JOIN users AS u ON u.id = s.user_id WHERE s.token_hash = ?",
        (token_hash,),
    ).fetchone()
    if raw is None:
        return None
    return SessionRow(token_hash=raw[0], user_id=UserId(raw[1]), expires_at=raw[2])


def delete_session(conn: sqlite3.Connection, token_hash: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
    conn.commit()


def delete_expired_sessions(conn: sqlite3.Connection, now: int) -> None:
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
    conn.commit()
