"""Web console users — today only the admin, defined by env.

Env stays the source of the admin's login for good: every start brings the
admin's row in line with ``CONSOLE_USER`` and ``CONSOLE_PASSWORD``, so
access to the host is always enough to get back into the console. The row
keeps its id across name and password changes.
"""

import logging
import secrets
import sqlite3

from relay_core.console_db.connection import connect
from relay_core.console_db.users import UserId, get_admin, save_admin

from .passwords import hash_password, is_hash_outdated, is_password_correct
from .settings import get_admin_sign_in_name, get_console_password

log = logging.getLogger("console.auth.users")


def new_user_id() -> UserId:
    """Return a new random user id: 32 lowercase hex characters."""
    return UserId(secrets.token_hex(16))


def sync_admin_from_env(*, now: int, db_path: str | None = None) -> UserId:
    """Create or update the admin from ``CONSOLE_USER`` / ``CONSOLE_PASSWORD``.

    The env password is checked against the stored hash and hashed again
    only when it changed (or when the hashing parameters did). A changed
    password ends the admin's sessions; an unchanged one leaves them, so a
    restart does not sign the admin out.

    Blocking (SQLite, Argon2) — call once at startup, before the API
    serves and with the web console on.

    Returns the admin's id.

    Raises:
        SystemExit: When ``CONSOLE_USER`` or ``CONSOLE_PASSWORD`` is invalid,
            or the config store cannot be read or written.
    """
    sign_in_name = get_admin_sign_in_name()
    password = get_console_password()
    try:
        with connect(db_path) as conn:
            admin = get_admin(conn)

            is_password_changed = admin is None or not is_password_correct(
                password, admin.password_hash,
            )
            if admin is None or is_password_changed or is_hash_outdated(admin.password_hash):
                password_hash = hash_password(password)
            else:
                password_hash = admin.password_hash

            admin_id = save_admin(
                conn,
                id_if_new=new_user_id(),
                sign_in_name=sign_in_name,
                password_hash=password_hash,
                is_password_changed=is_password_changed,
                now=now,
            )
    except (sqlite3.Error, OSError) as exc:
        # The type only: the message can hold the file path.
        raise SystemExit(
            "Cannot create or update the web console admin in the config store "
            f"({type(exc).__name__}) — check CONSOLE_DB_PATH and the relay-config volume"
        ) from exc

    if admin is None:
        log.info("Web console: admin user created from CONSOLE_USER / CONSOLE_PASSWORD")
    elif is_password_changed:
        log.info("Web console: CONSOLE_PASSWORD changed — the admin's sessions were ended")
    return admin_id
