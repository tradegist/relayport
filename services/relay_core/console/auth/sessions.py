"""Sign-in and sessions.

A user signs in with a sign-in name and a password, checked against the
Argon2id hash in the users table (``users.sync_admin_from_env`` keeps the
admin's row in line with ``CONSOLE_USER`` / ``CONSOLE_PASSWORD``). The
server issues a random session token and stores only its SHA-256 hash.

A session belongs to a user. It ends when it expires, when the user logs
out, when the user's password changes or when the user is deleted.

Every function here blocks (SQLite, and Argon2 for ``sign_in``) and opens
its own connection: call them from a worker thread, and ``sign_in`` only
through ``sign_in_limits.PasswordCheckQueue``.
"""

import hashlib
import secrets
from dataclasses import dataclass

from relay_core.console_db.connection import connect
from relay_core.console_db.sessions import (
    delete_expired_sessions,
    delete_session,
    get_session,
    insert_session_if_password_unchanged,
)
from relay_core.console_db.users import UserId, get_user_by_sign_in_name
from relay_core.request_text import encode_request_text

from .passwords import hash_password, is_password_correct


@dataclass(frozen=True, slots=True)
class Session:
    token: str
    # The signed-in user. Handlers take the user from here, never from the
    # URL or the request body.
    user_id: UserId
    expires_at: int


def normalise_sign_in_name(sign_in_name: str) -> str:
    """Return *sign_in_name* as stored and compared: trimmed, lower case."""
    return sign_in_name.strip().lower()


def _hash_token(token: str) -> str:
    # A token comes from a cookie: see ``encode_request_text``.
    return hashlib.sha256(encode_request_text(token)).hexdigest()


def create_session(
    user_id: UserId,
    password_hash: str,
    *,
    ttl_s: int,
    now: int,
    db_path: str | None = None,
) -> Session | None:
    """Issue a session for a user whose password was just checked.

    *password_hash* is the stored hash the password was checked against.
    Returns None when the user was deleted or changed password since (see
    ``insert_session_if_password_unchanged``). Also prunes expired sessions.
    """
    token = secrets.token_urlsafe(32)
    expires_at = now + ttl_s
    with connect(db_path) as conn:
        delete_expired_sessions(conn, now)
        is_stored = insert_session_if_password_unchanged(
            conn,
            token_hash=_hash_token(token),
            user_id=user_id,
            password_hash=password_hash,
            created_at=now,
            expires_at=expires_at,
        )
    if not is_stored:
        return None
    return Session(token=token, user_id=user_id, expires_at=expires_at)


def sign_in(
    sign_in_name: str,
    password: str,
    *,
    ttl_s: int,
    now: int,
    db_path: str | None = None,
) -> Session | None:
    """Check a sign-in name and password, and issue a session when they match.

    Returns None for an unknown name and for a wrong password alike. Both
    cost one Argon2 run, so the response time does not tell which it was.
    Run it through ``PasswordCheckQueue``.
    """
    with connect(db_path) as conn:
        user = get_user_by_sign_in_name(conn, normalise_sign_in_name(sign_in_name))
    if user is None:
        # Hashing costs what checking does; the result is thrown away.
        hash_password(password)
        return None
    if not is_password_correct(password, user.password_hash):
        return None
    return create_session(
        user.id, user.password_hash, ttl_s=ttl_s, now=now, db_path=db_path,
    )


def check_session(
    token: str, *, now: int, db_path: str | None = None,
) -> Session | None:
    """Return the session *token* belongs to, or None if it is not valid.

    Not valid means: unknown token, expired, or its user no longer exists.
    A password change deletes the user's sessions, so those are unknown.
    """
    with connect(db_path) as conn:
        row = get_session(conn, _hash_token(token))
    if row is None or row.expires_at <= now:
        return None
    return Session(token=token, user_id=row.user_id, expires_at=row.expires_at)


def end_session(token: str, db_path: str | None = None) -> None:
    with connect(db_path) as conn:
        delete_session(conn, _hash_token(token))
