"""Unit tests for sign-in and sessions."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relay_core.console.auth import sessions
from relay_core.console.auth.passwords import hash_password, is_password_correct
from relay_core.console.auth.sessions import (
    Session,
    check_session,
    create_session,
    end_session,
    normalise_sign_in_name,
    sign_in,
)
from relay_core.console_db.connection import connect
from relay_core.console_db.sessions import get_session
from relay_core.console_db.users import UserId, get_user_by_sign_in_name

_PASSWORD = "correct-horse-battery"

_OTHER_PASSWORD = "another-long-password"

_ADMIN_ID = UserId("a" * 32)

_USER_ID = UserId("b" * 32)

# Hashed once for the whole module: each hash is an Argon2 run.
_PASSWORD_HASH = hash_password(_PASSWORD)

_OTHER_PASSWORD_HASH = hash_password(_OTHER_PASSWORD)


class _UsersTestCase(unittest.TestCase):
    """A throwaway config store holding an admin and one other user."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "console.db")
        self._insert_user(_ADMIN_ID, "admin", _PASSWORD_HASH, is_admin=True)
        self._insert_user(_USER_ID, "user@example.com", _OTHER_PASSWORD_HASH, is_admin=False)

    def _insert_user(
        self, user_id: UserId, sign_in_name: str, password_hash: str, *, is_admin: bool,
    ) -> None:
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO users (id, sign_in_name, password_hash, is_admin,"
                " created_at, password_changed_at) VALUES (?, ?, ?, ?, 0, 0)",
                (user_id, sign_in_name, password_hash, int(is_admin)),
            )
            conn.commit()

    def _run_sql(self, sql: str, *params: str) -> None:
        with connect(self.db_path) as conn:
            conn.execute(sql, params)
            conn.commit()

    def _session_count(self) -> int:
        with connect(self.db_path) as conn:
            count: int = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        return count

    def _create_session(
        self, user_id: UserId = _ADMIN_ID, *, ttl_s: int = 3600, now: int = 1000,
    ) -> Session:
        password_hash = _PASSWORD_HASH if user_id == _ADMIN_ID else _OTHER_PASSWORD_HASH
        session = create_session(
            user_id, password_hash, ttl_s=ttl_s, now=now, db_path=self.db_path,
        )
        if session is None:
            self.fail("create_session returned no session")
        return session


class TestNormaliseSignInName(unittest.TestCase):
    def test_trims_and_lower_cases(self) -> None:
        self.assertEqual(normalise_sign_in_name("  Admin "), "admin")
        self.assertEqual(normalise_sign_in_name("User@Example.COM"), "user@example.com")


class TestSignIn(_UsersTestCase):
    def _sign_in(self, sign_in_name: str, password: str) -> Session | None:
        return sign_in(sign_in_name, password, ttl_s=3600, now=1000, db_path=self.db_path)

    def test_right_name_and_password_issue_a_session_for_that_user(self) -> None:
        session = self._sign_in("admin", _PASSWORD)
        self.assertIsNotNone(session)
        if session is not None:
            self.assertEqual((session.user_id, session.expires_at), (_ADMIN_ID, 4600))
            self.assertEqual(
                check_session(session.token, now=1001, db_path=self.db_path), session,
            )

    def test_each_user_gets_their_own_session(self) -> None:
        session = self._sign_in("user@example.com", _OTHER_PASSWORD)
        self.assertIsNotNone(session)
        if session is not None:
            self.assertEqual(session.user_id, _USER_ID)

    def test_sign_in_name_is_not_case_sensitive(self) -> None:
        self.assertIsNotNone(self._sign_in("  ADMIN ", _PASSWORD))

    def test_password_is_case_sensitive_and_not_trimmed(self) -> None:
        self.assertIsNone(self._sign_in("admin", _PASSWORD.upper()))
        self.assertIsNone(self._sign_in("admin", f" {_PASSWORD}"))

    def test_wrong_password(self) -> None:
        self.assertIsNone(self._sign_in("admin", "not-the-password"))
        self.assertEqual(self._session_count(), 0)

    def test_another_users_password_does_not_work(self) -> None:
        self.assertIsNone(self._sign_in("admin", _OTHER_PASSWORD))
        self.assertIsNone(self._sign_in("user@example.com", _PASSWORD))

    def test_unknown_name(self) -> None:
        self.assertIsNone(self._sign_in("nobody", _PASSWORD))
        self.assertEqual(self._session_count(), 0)

    def test_unknown_name_costs_one_hash_like_a_wrong_password(self) -> None:
        """Otherwise the response time would tell which names exist."""
        with patch.object(sessions, "hash_password", wraps=hash_password) as hashed, \
             patch.object(sessions, "is_password_correct", wraps=is_password_correct) as checked:
            self._sign_in("nobody", "not-the-password")
            self.assertEqual((hashed.call_count, checked.call_count), (1, 0))
            self._sign_in("admin", "not-the-password")
            self.assertEqual((hashed.call_count, checked.call_count), (1, 1))

    def test_user_with_a_damaged_hash_cannot_sign_in(self) -> None:
        self._run_sql("UPDATE users SET password_hash = '' WHERE id = ?", _ADMIN_ID)
        with self.assertLogs("console.auth.passwords", "ERROR"):
            self.assertIsNone(self._sign_in("admin", ""))
            self.assertIsNone(self._sign_in("admin", _PASSWORD))

    def test_sign_in_records_when_it_happened(self) -> None:
        self._sign_in("admin", _PASSWORD)
        with connect(self.db_path) as conn:
            admin = get_user_by_sign_in_name(conn, "admin")
            other = get_user_by_sign_in_name(conn, "user@example.com")
        self.assertIsNotNone(admin)
        self.assertIsNotNone(other)
        if admin is not None and other is not None:
            self.assertEqual(admin.last_sign_in_at, 1000)
            self.assertIsNone(other.last_sign_in_at)


class TestSessions(_UsersTestCase):
    def test_created_session_is_valid_until_expiry(self) -> None:
        session = self._create_session()
        self.assertEqual(session.expires_at, 4600)
        self.assertEqual(check_session(session.token, now=1001, db_path=self.db_path), session)
        self.assertEqual(check_session(session.token, now=4599, db_path=self.db_path), session)

    def test_session_names_its_user(self) -> None:
        session = self._create_session(_USER_ID)
        checked = check_session(session.token, now=1001, db_path=self.db_path)
        self.assertIsNotNone(checked)
        if checked is not None:
            self.assertEqual(checked.user_id, _USER_ID)

    def test_expired_session_is_rejected(self) -> None:
        session = self._create_session()
        self.assertIsNone(check_session(session.token, now=4600, db_path=self.db_path))

    def test_unknown_token_is_rejected(self) -> None:
        self._create_session()
        self.assertIsNone(check_session("forged", now=1001, db_path=self.db_path))

    def test_no_session_when_the_password_changed_since_it_was_checked(self) -> None:
        self._run_sql("UPDATE users SET password_hash = 'a-newer-hash' WHERE id = ?", _ADMIN_ID)
        session = create_session(
            _ADMIN_ID, _PASSWORD_HASH, ttl_s=3600, now=1000, db_path=self.db_path,
        )
        self.assertIsNone(session)
        self.assertEqual(self._session_count(), 0)

    def test_session_ends_when_its_user_is_deleted(self) -> None:
        session = self._create_session(_USER_ID)
        admin_session = self._create_session(_ADMIN_ID)
        self._run_sql("DELETE FROM users WHERE id = ?", _USER_ID)
        self.assertIsNone(check_session(session.token, now=1001, db_path=self.db_path))
        self.assertIsNotNone(check_session(admin_session.token, now=1001, db_path=self.db_path))

    def test_only_a_hash_of_the_token_is_stored(self) -> None:
        session = self._create_session()
        with connect(self.db_path) as conn:
            self.assertIsNone(get_session(conn, session.token))
            stored = conn.execute("SELECT token_hash, user_id FROM sessions").fetchall()
        self.assertEqual(len(stored), 1)
        self.assertNotIn(session.token, stored[0])

    def test_tokens_are_unique(self) -> None:
        self.assertNotEqual(self._create_session().token, self._create_session().token)

    def test_end_session_ends_that_session_only(self) -> None:
        session = self._create_session()
        other = self._create_session()
        end_session(session.token, db_path=self.db_path)
        self.assertIsNone(check_session(session.token, now=1001, db_path=self.db_path))
        self.assertIsNotNone(check_session(other.token, now=1001, db_path=self.db_path))

    def test_login_prunes_expired_sessions(self) -> None:
        self._create_session(ttl_s=10, now=1000)
        self._create_session(ttl_s=10, now=2000)
        self.assertEqual(self._session_count(), 1)


if __name__ == "__main__":
    unittest.main()
