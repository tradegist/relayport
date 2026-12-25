"""Sign-in sessions — SQL of the ``sessions`` table.

Every function takes a connection that the caller opened with
``connection.connect()`` in the thread that uses it, and every write
commits. Only a SHA-256 of a session token is stored.

The rules of a session (who gets one, when it ends) are in
``relay_core.console.auth.sessions``.
"""

import contextlib
import sqlite3
from dataclasses import dataclass

from .users import UserId


@dataclass(frozen=True, slots=True)
class SessionRow:
    token_hash: str
    user_id: UserId
    expires_at: int


def create_sessions_table(conn: sqlite3.Connection) -> None:
    """Create the sessions table if it is missing. Does not commit.

    Called on every connection open (``connection.init_db``), so it must
    stay cheap: in the steady state it only reads.
    """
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
