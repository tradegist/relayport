"""Unit tests for the users and sessions tables of the config store."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from relay_core.console.auth.store import (
    UserId,
    delete_expired_sessions,
    delete_session,
    get_admin,
    get_session,
    get_user_by_sign_in_name,
    insert_session_if_password_unchanged,
    save_admin,
)
from relay_core.console.db import connect


class _StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "config" / "console.db")


_ADMIN_ID = UserId("a" * 32)

_USER_ID = UserId("b" * 32)


def _save_admin(
    conn: sqlite3.Connection,
    *,
    id_if_new: UserId = _ADMIN_ID,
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


def _insert_user(
    conn: sqlite3.Connection,
    user_id: UserId = _USER_ID,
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


def _insert_session(
    conn: sqlite3.Connection,
    token_hash: str,
    *,
    user_id: UserId = _ADMIN_ID,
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


def _session_count(conn: sqlite3.Connection) -> int:
    count: int = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    return count


class TestUsers(_StoreTestCase):
    def test_no_admin_at_first(self) -> None:
        with connect(self.db_path) as conn:
            self.assertIsNone(get_admin(conn))

    def test_save_admin_creates_it(self) -> None:
        with connect(self.db_path) as conn:
            self.assertEqual(_save_admin(conn), _ADMIN_ID)
            admin = get_admin(conn)
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual(
                (admin.id, admin.sign_in_name, admin.password_hash, admin.is_admin),
                (_ADMIN_ID, "admin", "hash-1", True),
            )
            self.assertEqual((admin.created_at, admin.password_changed_at), (100, 100))
            self.assertIsNone(admin.last_sign_in_at)

    def test_admin_is_committed(self) -> None:
        with connect(self.db_path) as conn:
            _save_admin(conn)
        with connect(self.db_path) as conn:
            self.assertIsNotNone(get_admin(conn))

    def test_save_admin_keeps_the_id_and_creation_time(self) -> None:
        """The id is permanent: everything the admin owns will be keyed on it."""
        with connect(self.db_path) as conn:
            _save_admin(conn)
            saved_id = _save_admin(
                conn, id_if_new=UserId("c" * 32), sign_in_name="root",
                password_hash="hash-2", now=500,
            )
            admin = get_admin(conn)
            user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        self.assertEqual(saved_id, _ADMIN_ID)
        self.assertEqual(user_count, 1)
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual(
                (admin.id, admin.sign_in_name, admin.password_hash),
                (_ADMIN_ID, "root", "hash-2"),
            )
            self.assertEqual((admin.created_at, admin.password_changed_at), (100, 500))

    def test_changed_password_ends_the_admins_sessions_only(self) -> None:
        with connect(self.db_path) as conn:
            _save_admin(conn)
            _insert_user(conn)
            _insert_session(conn, "admin-session")
            _insert_session(conn, "user-session", user_id=_USER_ID, password_hash="user-hash")
            _save_admin(conn, password_hash="hash-2", is_password_changed=True)
            self.assertIsNone(get_session(conn, "admin-session"))
            self.assertIsNotNone(get_session(conn, "user-session"))

    def test_unchanged_password_keeps_sessions_and_the_change_time(self) -> None:
        with connect(self.db_path) as conn:
            _save_admin(conn)
            _insert_session(conn, "admin-session")
            _save_admin(conn, sign_in_name="root", is_password_changed=False, now=500)
            admin = get_admin(conn)
            self.assertIsNotNone(get_session(conn, "admin-session"))
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual(admin.password_changed_at, 100)

    def test_a_second_admin_row_is_refused(self) -> None:
        with connect(self.db_path) as conn:
            _save_admin(conn)
            with self.assertRaises(sqlite3.IntegrityError):
                _insert_user(conn, is_admin=True)

    def test_sign_in_names_are_unique(self) -> None:
        with connect(self.db_path) as conn:
            _insert_user(conn)
            with self.assertRaises(sqlite3.IntegrityError):
                _insert_user(conn, UserId("c" * 32))

    def test_failed_save_writes_nothing(self) -> None:
        """A sign-in name taken by another user: the admin row is left as it was."""
        with connect(self.db_path) as conn:
            _save_admin(conn)
            _insert_user(conn)
            _insert_session(conn, "admin-session")
            with self.assertRaises(sqlite3.IntegrityError):
                _save_admin(conn, sign_in_name="user@example.com", password_hash="hash-2")
            admin = get_admin(conn)
            self.assertIsNotNone(get_session(conn, "admin-session"))
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual((admin.sign_in_name, admin.password_hash), ("admin", "hash-1"))

    def test_get_user_by_sign_in_name(self) -> None:
        with connect(self.db_path) as conn:
            _save_admin(conn)
            _insert_user(conn)
            user = get_user_by_sign_in_name(conn, "user@example.com")
            self.assertIsNone(get_user_by_sign_in_name(conn, "nobody@example.com"))
        self.assertIsNotNone(user)
        if user is not None:
            self.assertEqual((user.id, user.is_admin), (_USER_ID, False))


class TestSessions(_StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        with connect(self.db_path) as conn:
            _save_admin(conn)

    def test_insert_and_get(self) -> None:
        with connect(self.db_path) as conn:
            self.assertTrue(_insert_session(conn, "h1"))
            row = get_session(conn, "h1")
        self.assertIsNotNone(row)
        if row is not None:
            self.assertEqual((row.token_hash, row.user_id, row.expires_at), ("h1", _ADMIN_ID, 200))

    def test_insert_records_the_sign_in_time(self) -> None:
        with connect(self.db_path) as conn:
            _insert_session(conn, "h1", created_at=321)
            admin = get_admin(conn)
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual(admin.last_sign_in_at, 321)

    def test_insert_is_committed(self) -> None:
        with connect(self.db_path) as conn:
            _insert_session(conn, "h1")
        with connect(self.db_path) as conn:
            self.assertIsNotNone(get_session(conn, "h1"))

    def test_no_session_when_the_password_changed_since_it_was_checked(self) -> None:
        """A sign-in that overlaps a password change must not leave a session."""
        with connect(self.db_path) as conn:
            self.assertFalse(_insert_session(conn, "h1", password_hash="an-older-hash"))
            self.assertEqual(_session_count(conn), 0)
            admin = get_admin(conn)
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertIsNone(admin.last_sign_in_at)

    def test_no_session_for_a_user_that_does_not_exist(self) -> None:
        with connect(self.db_path) as conn:
            self.assertFalse(_insert_session(conn, "h1", user_id=_USER_ID))
            self.assertEqual(_session_count(conn), 0)

    def test_session_of_a_deleted_user_is_not_returned(self) -> None:
        with connect(self.db_path) as conn:
            _insert_user(conn)
            _insert_session(conn, "h1", user_id=_USER_ID, password_hash="user-hash")
            self.assertIsNotNone(get_session(conn, "h1"))
            conn.execute("DELETE FROM users WHERE id = ?", (_USER_ID,))
            conn.commit()
            self.assertIsNone(get_session(conn, "h1"))

    def test_get_unknown_returns_none(self) -> None:
        with connect(self.db_path) as conn:
            self.assertIsNone(get_session(conn, "nope"))

    def test_delete(self) -> None:
        with connect(self.db_path) as conn:
            _insert_session(conn, "h1")
            delete_session(conn, "h1")
            self.assertIsNone(get_session(conn, "h1"))

    def test_delete_expired_keeps_live_sessions(self) -> None:
        with connect(self.db_path) as conn:
            _insert_session(conn, "old", created_at=0, expires_at=100)
            _insert_session(conn, "edge", created_at=0, expires_at=150)
            _insert_session(conn, "live", created_at=0, expires_at=151)
            delete_expired_sessions(conn, now=150)
            self.assertIsNone(get_session(conn, "old"))
            self.assertIsNone(get_session(conn, "edge"))
            self.assertIsNotNone(get_session(conn, "live"))


class TestSessionsTableFromBeforeUsers(_StoreTestCase):
    """Sessions used to be keyed on a fingerprint of the one shared password."""

    def _session_columns(self, conn: sqlite3.Connection) -> set[str]:
        return {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}

    def _create_old_table(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE sessions (token_hash TEXT PRIMARY KEY,"
            " password_fp TEXT NOT NULL, created_at INTEGER NOT NULL,"
            " expires_at INTEGER NOT NULL)"
        )
        conn.execute("INSERT INTO sessions VALUES ('old-hash', 'old-fp', 0, 9999999999)")
        conn.commit()
        conn.close()

    def test_old_table_is_replaced_and_its_rows_are_gone(self) -> None:
        self._create_old_table()
        with connect(self.db_path) as conn:
            self.assertEqual(
                self._session_columns(conn),
                {"token_hash", "user_id", "created_at", "expires_at"},
            )
            self.assertEqual(_session_count(conn), 0)
            _save_admin(conn)
            self.assertTrue(_insert_session(conn, "h1"))

    def test_current_table_is_left_alone_on_every_later_open(self) -> None:
        """The drop must fire for the old shape only, or every open would sign everyone out."""
        self._create_old_table()
        with connect(self.db_path) as conn:
            _save_admin(conn)
            _insert_session(conn, "h1")
        with connect(self.db_path) as conn:
            self.assertIsNotNone(get_session(conn, "h1"))


if __name__ == "__main__":
    unittest.main()
