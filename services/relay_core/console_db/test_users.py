"""Unit tests for the users table of the console db."""

import sqlite3
import unittest

from relay_core.console_db.connection import connect
from relay_core.console_db.sessions import get_session
from relay_core.console_db.test_support import (
    ADMIN_ID,
    USER_ID,
    StoreTestCase,
    insert_session,
    insert_user,
    save_test_admin,
)
from relay_core.console_db.users import UserId, get_admin, get_user_by_sign_in_name


class TestUsers(StoreTestCase):
    def test_no_admin_at_first(self) -> None:
        with connect(self.db_path) as conn:
            self.assertIsNone(get_admin(conn))

    def test_save_admin_creates_it(self) -> None:
        with connect(self.db_path) as conn:
            self.assertEqual(save_test_admin(conn), ADMIN_ID)
            admin = get_admin(conn)
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual(
                (admin.id, admin.sign_in_name, admin.password_hash, admin.is_admin),
                (ADMIN_ID, "admin", "hash-1", True),
            )
            self.assertEqual((admin.created_at, admin.password_changed_at), (100, 100))
            self.assertIsNone(admin.last_sign_in_at)

    def test_admin_is_committed(self) -> None:
        with connect(self.db_path) as conn:
            save_test_admin(conn)
        with connect(self.db_path) as conn:
            self.assertIsNotNone(get_admin(conn))

    def test_save_admin_keeps_the_id_and_creation_time(self) -> None:
        """The id is permanent: everything the admin owns will be keyed on it."""
        with connect(self.db_path) as conn:
            save_test_admin(conn)
            saved_id = save_test_admin(
                conn, id_if_new=UserId("c" * 32), sign_in_name="root",
                password_hash="hash-2", now=500,
            )
            admin = get_admin(conn)
            user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        self.assertEqual(saved_id, ADMIN_ID)
        self.assertEqual(user_count, 1)
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual(
                (admin.id, admin.sign_in_name, admin.password_hash),
                (ADMIN_ID, "root", "hash-2"),
            )
            self.assertEqual((admin.created_at, admin.password_changed_at), (100, 500))

    def test_changed_password_ends_the_admins_sessions_only(self) -> None:
        with connect(self.db_path) as conn:
            save_test_admin(conn)
            insert_user(conn)
            insert_session(conn, "admin-session")
            insert_session(conn, "user-session", user_id=USER_ID, password_hash="user-hash")
            save_test_admin(conn, password_hash="hash-2", is_password_changed=True)
            self.assertIsNone(get_session(conn, "admin-session"))
            self.assertIsNotNone(get_session(conn, "user-session"))

    def test_unchanged_password_keeps_sessions_and_the_change_time(self) -> None:
        with connect(self.db_path) as conn:
            save_test_admin(conn)
            insert_session(conn, "admin-session")
            save_test_admin(conn, sign_in_name="root", is_password_changed=False, now=500)
            admin = get_admin(conn)
            self.assertIsNotNone(get_session(conn, "admin-session"))
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual(admin.password_changed_at, 100)

    def test_a_second_admin_row_is_refused(self) -> None:
        with connect(self.db_path) as conn:
            save_test_admin(conn)
            with self.assertRaises(sqlite3.IntegrityError):
                insert_user(conn, is_admin=True)

    def test_sign_in_names_are_unique(self) -> None:
        with connect(self.db_path) as conn:
            insert_user(conn)
            with self.assertRaises(sqlite3.IntegrityError):
                insert_user(conn, UserId("c" * 32))

    def test_failed_save_writes_nothing(self) -> None:
        """A sign-in name taken by another user: the admin row is left as it was."""
        with connect(self.db_path) as conn:
            save_test_admin(conn)
            insert_user(conn)
            insert_session(conn, "admin-session")
            with self.assertRaises(sqlite3.IntegrityError):
                save_test_admin(conn, sign_in_name="user@example.com", password_hash="hash-2")
            admin = get_admin(conn)
            self.assertIsNotNone(get_session(conn, "admin-session"))
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual((admin.sign_in_name, admin.password_hash), ("admin", "hash-1"))

    def test_get_user_by_sign_in_name(self) -> None:
        with connect(self.db_path) as conn:
            save_test_admin(conn)
            insert_user(conn)
            user = get_user_by_sign_in_name(conn, "user@example.com")
            self.assertIsNone(get_user_by_sign_in_name(conn, "nobody@example.com"))
        self.assertIsNotNone(user)
        if user is not None:
            self.assertEqual((user.id, user.is_admin), (USER_ID, False))


if __name__ == "__main__":
    unittest.main()
