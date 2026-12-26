"""Shared helpers for the console db tests.

Named ``test_*`` so that it stays out of the Docker image like every other
test file. It holds no tests.
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from relay_core.console_db.sessions import (
    insert_session_if_password_unchanged,
)
from relay_core.console_db.users import UserId, owner_id_of_user, save_admin


class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "config" / "console.sqlite")


ADMIN_ID = UserId("a" * 32)

USER_ID = UserId("b" * 32)

# What each of them owns is keyed on these.
ADMIN_OWNER_ID = owner_id_of_user(ADMIN_ID)

USER_OWNER_ID = owner_id_of_user(USER_ID)


def save_test_admin(
    conn: sqlite3.Connection,
    *,
    id_if_new: UserId = ADMIN_ID,
    sign_in_name: str = "admin",
    password_hash: str = "hash-1",
    is_password_changed: bool = True,
    now: int = 100,
) -> UserId:
    return save_admin(
        conn,
        id_if_new=id_if_new,
        sign_in_name=sign_in_name,
        password_hash=password_hash,
        is_password_changed=is_password_changed,
        now=now,
    )


def insert_user(
    conn: sqlite3.Connection,
    user_id: UserId = USER_ID,
    *,
    sign_in_name: str = "user@example.com",
    password_hash: str = "user-hash",
    is_admin: bool = False,
) -> None:
    """Insert a user directly: nothing creates one but the admin yet."""
    conn.execute(
        "INSERT INTO users (id, sign_in_name, password_hash, is_admin, created_at,"
        " password_changed_at) VALUES (?, ?, ?, ?, 100, 100)",
        (user_id, sign_in_name, password_hash, int(is_admin)),
    )
    conn.commit()


def insert_session(
    conn: sqlite3.Connection,
    token_hash: str,
    *,
    user_id: UserId = ADMIN_ID,
    password_hash: str = "hash-1",
    created_at: int = 100,
    expires_at: int = 200,
) -> bool:
    return insert_session_if_password_unchanged(
        conn,
        token_hash=token_hash,
        user_id=user_id,
        password_hash=password_hash,
        created_at=created_at,
        expires_at=expires_at,
    )


def count_sessions(conn: sqlite3.Connection) -> int:
    count: int = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    return count
