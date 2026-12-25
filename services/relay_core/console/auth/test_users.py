"""Unit tests for web console users (the admin, kept in line with env)."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from argon2 import PasswordHasher

from relay_core.console.auth import users
from relay_core.console.auth.passwords import (
    hash_password,
    is_hash_outdated,
    is_password_correct,
)
from relay_core.console.auth.sessions import check_session, sign_in
from relay_core.console.auth.users import new_user_id, sync_admin_from_env
from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import NotifierRow, insert_notifier, list_notifiers
from relay_core.console_db.users import UserRow, get_admin

_PASSWORD = "correct-horse-battery"
_NEW_PASSWORD = "a-brand-new-password"


class TestNewUserId(unittest.TestCase):
    def test_is_random_fixed_length_lowercase_hex(self) -> None:
        user_id = new_user_id()
        self.assertRegex(user_id, r"^[0-9a-f]{32}$")
        self.assertNotEqual(user_id, new_user_id())


class _AdminTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "console.db")
        patcher = patch.dict(os.environ, {"CONSOLE_PASSWORD": _PASSWORD})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONSOLE_USER", None)

    def _sync(self, now: int = 1000) -> str:
        return sync_admin_from_env(now=now, db_path=self.db_path)

    def _admin(self) -> UserRow:
        with connect(self.db_path) as conn:
            admin = get_admin(conn)
        if admin is None:
            self.fail("no admin in the store")
        return admin

    def _sign_in(self, sign_in_name: str = "admin", password: str = _PASSWORD) -> str | None:
        session = sign_in(sign_in_name, password, ttl_s=3600, now=1000, db_path=self.db_path)
        return None if session is None else session.token

    def _is_signed_in(self, token: str) -> bool:
        return check_session(token, now=1001, db_path=self.db_path) is not None


class TestSyncAdminFromEnv(_AdminTestCase):
    def test_first_start_creates_the_admin(self) -> None:
        with self.assertLogs("console.auth.users", "INFO"):
            admin_id = self._sync()
        admin = self._admin()
        self.assertEqual((admin.id, admin.sign_in_name, admin.is_admin), (admin_id, "admin", True))
        self.assertRegex(admin.id, r"^[0-9a-f]{32}$")
        self.assertEqual((admin.created_at, admin.password_changed_at), (1000, 1000))
        self.assertTrue(is_password_correct(_PASSWORD, admin.password_hash))

    def test_the_password_is_stored_as_a_hash_only(self) -> None:
        self._sync()
        self.assertNotIn(_PASSWORD, Path(self.db_path).read_bytes().decode("latin-1"))

    def test_console_user_sets_the_sign_in_name(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_USER": "Operator"}):
            self._sync()
        self.assertEqual(self._admin().sign_in_name, "operator")
        self.assertIsNotNone(self._sign_in("operator"))
        self.assertIsNone(self._sign_in("admin"))

    def test_restart_with_the_same_password_changes_nothing(self) -> None:
        """A restart must not sign the admin out, nor hash the password again."""
        self._sync()
        before = self._admin()
        token = self._sign_in()
        if token is None:
            self.fail("sign-in failed")

        with patch.object(users, "hash_password", wraps=hash_password) as hashed:
            admin_id = self._sync(now=5000)
        hashed.assert_not_called()
        after = self._admin()
        self.assertEqual(admin_id, before.id)
        self.assertEqual(after.password_hash, before.password_hash)
        self.assertEqual(after.password_changed_at, 1000)
        self.assertTrue(self._is_signed_in(token))

    def test_changed_password_ends_the_admins_sessions(self) -> None:
        self._sync()
        before = self._admin()
        token = self._sign_in()
        if token is None:
            self.fail("sign-in failed")

        with patch.dict(os.environ, {"CONSOLE_PASSWORD": _NEW_PASSWORD}), \
             self.assertLogs("console.auth.users", "INFO") as logs:
            admin_id = self._sync(now=5000)
        self.assertIn("sessions were ended", "\n".join(logs.output))

        after = self._admin()
        self.assertEqual(admin_id, before.id)
        self.assertEqual((after.id, after.created_at), (before.id, before.created_at))
        self.assertEqual(after.password_changed_at, 5000)
        self.assertFalse(self._is_signed_in(token))
        self.assertIsNone(self._sign_in(password=_PASSWORD))
        self.assertIsNotNone(self._sign_in(password=_NEW_PASSWORD))

    def test_changed_name_keeps_the_id_the_password_and_the_sessions(self) -> None:
        self._sync()
        before = self._admin()
        token = self._sign_in()
        if token is None:
            self.fail("sign-in failed")

        with patch.dict(os.environ, {"CONSOLE_USER": "root"}):
            self._sync(now=5000)
        after = self._admin()
        self.assertEqual((after.id, after.sign_in_name), (before.id, "root"))
        self.assertEqual(after.password_hash, before.password_hash)
        self.assertTrue(self._is_signed_in(token))
        self.assertIsNone(self._sign_in("admin"))
        self.assertIsNotNone(self._sign_in("root"))

    def test_hash_made_with_older_parameters_is_replaced_without_signing_out(self) -> None:
        self._sync()
        older = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(_PASSWORD)
        with connect(self.db_path) as conn:
            conn.execute("UPDATE users SET password_hash = ?", (older,))
            conn.commit()
        token = self._sign_in()
        if token is None:
            self.fail("sign-in failed")

        self._sync(now=5000)
        after = self._admin()
        self.assertFalse(is_hash_outdated(after.password_hash))
        self.assertTrue(is_password_correct(_PASSWORD, after.password_hash))
        self.assertEqual(after.password_changed_at, 1000)
        self.assertTrue(self._is_signed_in(token))

    def test_neither_password_nor_hash_is_logged(self) -> None:
        with self.assertLogs("console.auth.users", "INFO") as logs:
            self._sync()
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": _NEW_PASSWORD}), \
             self.assertLogs("console.auth.users", "INFO") as more_logs:
            self._sync()
        logged = "\n".join([*logs.output, *more_logs.output])
        for secret in (_PASSWORD, _NEW_PASSWORD, self._admin().password_hash):
            self.assertNotIn(secret, logged)


class TestSyncAdminFailsFast(_AdminTestCase):
    def test_invalid_password(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "fourteen-chars"}), \
             self.assertRaises(SystemExit) as ctx:
            self._sync()
        self.assertIn("CONSOLE_PASSWORD", str(ctx.exception))
        self.assertFalse(Path(self.db_path).exists())

    def test_invalid_user_name(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_USER": "admin@example.com"}), \
             self.assertRaises(SystemExit) as ctx:
            self._sync()
        self.assertIn("CONSOLE_USER", str(ctx.exception))
        self.assertFalse(Path(self.db_path).exists())

    def test_unusable_console_db(self) -> None:
        blocker = Path(self.db_path).parent / "not-a-directory"
        blocker.write_text("")
        with self.assertRaises(SystemExit) as ctx:
            sync_admin_from_env(now=1000, db_path=str(blocker / "console.db"))
        self.assertIn("CONSOLE_DB_PATH", str(ctx.exception))
        self.assertNotIn(str(blocker), str(ctx.exception))


class TestConsoleDbWithoutUsersTable(_AdminTestCase):
    """A console db with no users table and a sessions table keyed on ``password_fp``."""

    def setUp(self) -> None:
        super().setUp()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE sessions (token_hash TEXT PRIMARY KEY,"
            " password_fp TEXT NOT NULL, created_at INTEGER NOT NULL,"
            " expires_at INTEGER NOT NULL)"
        )
        conn.execute("INSERT INTO sessions VALUES ('old-hash', 'old-fp', 0, 9999999999)")
        conn.commit()
        conn.close()
        with connect(self.db_path) as store_conn:
            insert_notifier(store_conn, NotifierRow(
                id="n1", type="webhook", name="Prod hook", enabled=True, relays=None,
                settings_json='{"url":"https://example.com/hook"}',
                secrets_json='{"secret":"s3cret"}',
                created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            ))

    def test_admin_is_created_and_notifiers_are_untouched(self) -> None:
        self._sync()
        self.assertEqual(self._admin().sign_in_name, "admin")
        with connect(self.db_path) as conn:
            self.assertEqual([row.id for row in list_notifiers(conn)], ["n1"])

    def test_old_sessions_are_removed(self) -> None:
        self._sync()
        with connect(self.db_path) as conn:
            session_count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        self.assertEqual(session_count, 0)
        self.assertFalse(self._is_signed_in("old-hash"))
        self.assertIsNotNone(self._sign_in())


if __name__ == "__main__":
    unittest.main()
