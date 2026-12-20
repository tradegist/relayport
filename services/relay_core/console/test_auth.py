"""Unit tests for web console auth primitives (password, sessions, throttle)."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from relay_core.console import auth
from relay_core.console.auth import (
    LOGIN_WINDOW_S,
    MAX_LOGIN_ATTEMPTS,
    LoginThrottle,
    check_session,
    client_key,
    create_session,
    end_session,
    password_fingerprint,
    verify_password,
)
from relay_core.console.store import connect, get_session

_PASSWORD = "correct-horse-battery"


class TestVerifyPassword(unittest.TestCase):
    def test_match(self) -> None:
        self.assertTrue(verify_password(_PASSWORD, _PASSWORD))

    def test_mismatch(self) -> None:
        self.assertFalse(verify_password("wrong", _PASSWORD))

    def test_empty_configured_password_never_matches(self) -> None:
        """compare_digest("", "") is True — an unset password must not log anyone in."""
        self.assertFalse(verify_password("", ""))
        self.assertFalse(verify_password("anything", ""))

    def test_non_ascii_password(self) -> None:
        self.assertTrue(verify_password("pässwörd-長い-secret", "pässwörd-長い-secret"))
        self.assertFalse(verify_password("passwörd-長い-secret", "pässwörd-長い-secret"))


class TestPasswordFingerprint(unittest.TestCase):
    def test_stable_and_password_specific(self) -> None:
        self.assertEqual(password_fingerprint(_PASSWORD), password_fingerprint(_PASSWORD))
        self.assertNotEqual(password_fingerprint(_PASSWORD), password_fingerprint(_PASSWORD + "x"))

    def test_does_not_contain_the_password(self) -> None:
        self.assertNotIn(_PASSWORD, password_fingerprint(_PASSWORD))


class TestSessions(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "console.db")

    def test_created_session_is_valid_until_expiry(self) -> None:
        session = create_session(_PASSWORD, ttl_s=3600, now=1000, db_path=self.db_path)
        self.assertEqual(session.expires_at, 4600)
        self.assertEqual(
            check_session(session.token, _PASSWORD, now=1001, db_path=self.db_path), 4600,
        )
        self.assertEqual(
            check_session(session.token, _PASSWORD, now=4599, db_path=self.db_path), 4600,
        )

    def test_expired_session_is_rejected(self) -> None:
        session = create_session(_PASSWORD, ttl_s=3600, now=1000, db_path=self.db_path)
        self.assertIsNone(
            check_session(session.token, _PASSWORD, now=4600, db_path=self.db_path),
        )

    def test_unknown_token_is_rejected(self) -> None:
        create_session(_PASSWORD, ttl_s=3600, now=1000, db_path=self.db_path)
        self.assertIsNone(check_session("forged", _PASSWORD, now=1001, db_path=self.db_path))

    def test_changing_the_password_invalidates_sessions(self) -> None:
        session = create_session(_PASSWORD, ttl_s=3600, now=1000, db_path=self.db_path)
        self.assertIsNone(
            check_session(session.token, "a-brand-new-password", now=1001, db_path=self.db_path),
        )

    def test_only_a_hash_of_the_token_is_stored(self) -> None:
        session = create_session(_PASSWORD, ttl_s=3600, now=1000, db_path=self.db_path)
        with connect(self.db_path) as conn:
            self.assertIsNone(get_session(conn, session.token))
            stored = conn.execute("SELECT token_hash, password_fp FROM sessions").fetchall()
        self.assertEqual(len(stored), 1)
        self.assertNotIn(session.token, stored[0])
        self.assertNotIn(_PASSWORD, stored[0])

    def test_tokens_are_unique(self) -> None:
        a = create_session(_PASSWORD, ttl_s=3600, now=1000, db_path=self.db_path)
        b = create_session(_PASSWORD, ttl_s=3600, now=1000, db_path=self.db_path)
        self.assertNotEqual(a.token, b.token)

    def test_end_session(self) -> None:
        session = create_session(_PASSWORD, ttl_s=3600, now=1000, db_path=self.db_path)
        end_session(session.token, db_path=self.db_path)
        self.assertIsNone(
            check_session(session.token, _PASSWORD, now=1001, db_path=self.db_path),
        )

    def test_login_prunes_expired_sessions(self) -> None:
        create_session(_PASSWORD, ttl_s=10, now=1000, db_path=self.db_path)
        create_session(_PASSWORD, ttl_s=10, now=2000, db_path=self.db_path)
        with connect(self.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        self.assertEqual(count, 1)


class TestLoginThrottle(unittest.TestCase):
    def test_allows_up_to_the_limit_then_blocks(self) -> None:
        throttle = LoginThrottle()
        for _ in range(MAX_LOGIN_ATTEMPTS):
            self.assertEqual(throttle.register_attempt("a", now=100.0), 0)
        wait = throttle.register_attempt("a", now=100.0)
        self.assertEqual(wait, LOGIN_WINDOW_S)

    def test_blocked_attempts_do_not_extend_the_lockout(self) -> None:
        throttle = LoginThrottle(max_attempts=2, window_s=60)
        throttle.register_attempt("a", now=0.0)
        throttle.register_attempt("a", now=10.0)
        self.assertEqual(throttle.register_attempt("a", now=30.0), 30)
        self.assertEqual(throttle.register_attempt("a", now=59.0), 1)
        # The first attempt has aged out of the window — one slot is free again.
        self.assertEqual(throttle.register_attempt("a", now=60.0), 0)

    def test_clients_are_independent(self) -> None:
        throttle = LoginThrottle(max_attempts=1, window_s=60)
        self.assertEqual(throttle.register_attempt("a", now=0.0), 0)
        self.assertGreater(throttle.register_attempt("a", now=1.0), 0)
        self.assertEqual(throttle.register_attempt("b", now=1.0), 0)

    def test_reset_clears_the_count(self) -> None:
        throttle = LoginThrottle(max_attempts=1, window_s=60)
        throttle.register_attempt("a", now=0.0)
        throttle.reset("a")
        self.assertEqual(throttle.register_attempt("a", now=1.0), 0)

    def test_reset_of_unknown_client_is_harmless(self) -> None:
        LoginThrottle().reset("never-seen")

    @patch.object(auth, "_MAX_TRACKED_CLIENTS", 3)
    def test_fails_closed_when_too_many_clients_are_tracked(self) -> None:
        throttle = LoginThrottle(max_attempts=5, window_s=60)
        for client in ("a", "b", "c"):
            self.assertEqual(throttle.register_attempt(client, now=0.0), 0)
        # A fourth, untracked client is refused...
        self.assertGreater(throttle.register_attempt("d", now=1.0), 0)
        # ...known clients keep their own budget...
        self.assertEqual(throttle.register_attempt("a", now=1.0), 0)
        # ...and once the window has passed, stale entries make room.
        self.assertEqual(throttle.register_attempt("d", now=61.0), 0)


class TestClientKey(unittest.TestCase):
    def _request(self, forwarded: str | None, remote: str | None) -> MagicMock:
        request = MagicMock()
        request.headers = {} if forwarded is None else {"X-Forwarded-For": forwarded}
        request.remote = remote
        return request

    def test_uses_first_forwarded_hop(self) -> None:
        request = self._request("1.2.3.4, inner-proxy", "caddy")
        self.assertEqual(client_key(request), "1.2.3.4")

    def test_falls_back_to_peer(self) -> None:
        self.assertEqual(client_key(self._request(None, "1.2.3.4")), "1.2.3.4")

    def test_unknown_when_nothing_is_available(self) -> None:
        self.assertEqual(client_key(self._request(None, None)), "unknown")


if __name__ == "__main__":
    unittest.main()
