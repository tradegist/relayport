"""Unit tests for the sessions table of the console db."""

import sqlite3
import unittest
from pathlib import Path

from relay_core.console_db.connection import connect
from relay_core.console_db.sessions import (
    delete_expired_sessions,
    delete_session,
    get_session,
)
from relay_core.console_db.test_support import (
    ADMIN_ID,
    USER_ID,
    StoreTestCase,
    count_sessions,
    insert_session,
    insert_user,
    save_test_admin,
)
from relay_core.console_db.users import get_admin


class TestSessions(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        with connect(self.db_path) as conn:
            save_test_admin(conn)

    def test_insert_and_get(self) -> None:
        with connect(self.db_path) as conn:
            self.assertTrue(insert_session(conn, "h1"))
            row = get_session(conn, "h1")
        self.assertIsNotNone(row)
        if row is not None:
            self.assertEqual((row.token_hash, row.user_id, row.expires_at), ("h1", ADMIN_ID, 200))

    def test_insert_records_the_sign_in_time(self) -> None:
        with connect(self.db_path) as conn:
            insert_session(conn, "h1", created_at=321)
            admin = get_admin(conn)
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertEqual(admin.last_sign_in_at, 321)

    def test_insert_is_committed(self) -> None:
        with connect(self.db_path) as conn:
            insert_session(conn, "h1")
        with connect(self.db_path) as conn:
            self.assertIsNotNone(get_session(conn, "h1"))

    def test_no_session_when_the_password_changed_since_it_was_checked(self) -> None:
        """A sign-in that overlaps a password change must not leave a session."""
        with connect(self.db_path) as conn:
            self.assertFalse(insert_session(conn, "h1", password_hash="an-older-hash"))
            self.assertEqual(count_sessions(conn), 0)
            admin = get_admin(conn)
        self.assertIsNotNone(admin)
        if admin is not None:
            self.assertIsNone(admin.last_sign_in_at)

    def test_no_session_for_a_user_that_does_not_exist(self) -> None:
        with connect(self.db_path) as conn:
            self.assertFalse(insert_session(conn, "h1", user_id=USER_ID))
            self.assertEqual(count_sessions(conn), 0)

    def test_session_of_a_deleted_user_is_not_returned(self) -> None:
        with connect(self.db_path) as conn:
            insert_user(conn)
            insert_session(conn, "h1", user_id=USER_ID, password_hash="user-hash")
            self.assertIsNotNone(get_session(conn, "h1"))
            conn.execute("DELETE FROM users WHERE id = ?", (USER_ID,))
            conn.commit()
            self.assertIsNone(get_session(conn, "h1"))

    def test_get_unknown_returns_none(self) -> None:
        with connect(self.db_path) as conn:
            self.assertIsNone(get_session(conn, "nope"))

    def test_delete(self) -> None:
        with connect(self.db_path) as conn:
            insert_session(conn, "h1")
            delete_session(conn, "h1")
            self.assertIsNone(get_session(conn, "h1"))

    def test_delete_expired_keeps_live_sessions(self) -> None:
        with connect(self.db_path) as conn:
            insert_session(conn, "old", created_at=0, expires_at=100)
            insert_session(conn, "edge", created_at=0, expires_at=150)
            insert_session(conn, "live", created_at=0, expires_at=151)
            delete_expired_sessions(conn, now=150)
            self.assertIsNone(get_session(conn, "old"))
            self.assertIsNone(get_session(conn, "edge"))
            self.assertIsNotNone(get_session(conn, "live"))


class TestSessionsTableKeyedOnPasswordFingerprint(StoreTestCase):
    """A sessions table with a ``password_fp`` column: its rows belong to no user."""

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
            self.assertEqual(count_sessions(conn), 0)
            save_test_admin(conn)
            self.assertTrue(insert_session(conn, "h1"))

    def test_current_table_is_left_alone_on_every_later_open(self) -> None:
        """The drop must fire for the old shape only, or every open would sign everyone out."""
        self._create_old_table()
        with connect(self.db_path) as conn:
            save_test_admin(conn)
            insert_session(conn, "h1")
        with connect(self.db_path) as conn:
            self.assertIsNotNone(get_session(conn, "h1"))


if __name__ == "__main__":
    unittest.main()
