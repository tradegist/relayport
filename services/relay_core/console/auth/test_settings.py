"""Unit tests for the env getters of the console's sign-in."""

import os
import unittest
from unittest.mock import patch

from relay_core.console.auth.settings import (
    MAX_ADMIN_SIGN_IN_NAME_LENGTH,
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    get_admin_sign_in_name,
    get_console_password,
    get_session_ttl_s,
)


class TestGetAdminSignInName(unittest.TestCase):
    def test_default_is_admin(self) -> None:
        for env in ({}, {"CONSOLE_USER": ""}, {"CONSOLE_USER": "   "}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertEqual(get_admin_sign_in_name(), "admin")

    def test_returns_the_name_trimmed_and_in_lower_case(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_USER": "  Operator-1  "}, clear=True):
            self.assertEqual(get_admin_sign_in_name(), "operator-1")

    def test_email_address_fails_fast_without_echoing_it(self) -> None:
        """Every other user signs in with an email: the admin's name must not look like one."""
        with patch.dict(os.environ, {"CONSOLE_USER": "user@example.com"}, clear=True), \
             self.assertRaises(SystemExit) as ctx:
            get_admin_sign_in_name()
        self.assertIn("CONSOLE_USER", str(ctx.exception))
        self.assertIn("'@'", str(ctx.exception))
        self.assertNotIn("example.com", str(ctx.exception))

    def test_white_space_or_control_character_fails_fast(self) -> None:
        for value in ("two words", "tab\there", "bell\x07"):
            with self.subTest(value=value), \
                 patch.dict(os.environ, {"CONSOLE_USER": value}, clear=True), \
                 self.assertRaises(SystemExit) as ctx:
                get_admin_sign_in_name()
            self.assertIn("CONSOLE_USER", str(ctx.exception))

    def test_too_long_fails_fast(self) -> None:
        longest = "a" * MAX_ADMIN_SIGN_IN_NAME_LENGTH
        with patch.dict(os.environ, {"CONSOLE_USER": longest}, clear=True):
            self.assertEqual(get_admin_sign_in_name(), longest)
        with patch.dict(os.environ, {"CONSOLE_USER": longest + "a"}, clear=True), \
             self.assertRaises(SystemExit) as ctx:
            get_admin_sign_in_name()
        self.assertIn("too long", str(ctx.exception))


class TestGetConsolePassword(unittest.TestCase):
    def test_returns_stripped_password(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "  a-long-enough-password  "}, clear=True):
            self.assertEqual(get_console_password(), "a-long-enough-password")

    def test_missing_fails_fast(self) -> None:
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as ctx:
            get_console_password()
        self.assertIn("CONSOLE_PASSWORD is required", str(ctx.exception))

    def test_blank_fails_fast(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "   "}, clear=True), \
             self.assertRaises(SystemExit):
            get_console_password()

    def test_too_short_fails_fast_without_giving_it_or_its_length(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "short-pw"}, clear=True), \
             self.assertRaises(SystemExit) as ctx:
            get_console_password()
        self.assertIn("too short", str(ctx.exception))
        self.assertNotIn("short-pw", str(ctx.exception))
        self.assertNotIn("8", str(ctx.exception))

    def test_minimum_is_15_characters(self) -> None:
        """NIST SP 800-63B-4 for a password used alone — a change must be a decision."""
        self.assertEqual(MIN_PASSWORD_LENGTH, 15)
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "a" * 15}, clear=True):
            self.assertEqual(get_console_password(), "a" * 15)
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "a" * 14}, clear=True), \
             self.assertRaises(SystemExit) as ctx:
            get_console_password()
        self.assertIn("at least 15", str(ctx.exception))
        self.assertNotIn("14", str(ctx.exception))

    def test_too_long_fails_fast_without_giving_its_length(self) -> None:
        """Sign-in refuses a longer password, so the admin could never use it."""
        longest = "a" * MAX_PASSWORD_LENGTH
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": longest}, clear=True):
            self.assertEqual(get_console_password(), longest)
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": longest + "a"}, clear=True), \
             self.assertRaises(SystemExit) as ctx:
            get_console_password()
        self.assertIn(f"too long — must be at most {MAX_PASSWORD_LENGTH}", str(ctx.exception))
        self.assertNotIn(str(MAX_PASSWORD_LENGTH + 1), str(ctx.exception))


class TestGetSessionTtl(unittest.TestCase):
    def test_default_is_24_hours(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_session_ttl_s(), 24 * 3600)

    def test_reads_hours(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_SESSION_HOURS": "2"}, clear=True):
            self.assertEqual(get_session_ttl_s(), 7200)

    def test_out_of_range_fails_fast(self) -> None:
        for value in ("0", "-1", "721"):
            with self.subTest(value=value), \
                 patch.dict(os.environ, {"CONSOLE_SESSION_HOURS": value}, clear=True), \
                 self.assertRaises(SystemExit):
                get_session_ttl_s()

    def test_non_integer_fails_fast(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_SESSION_HOURS": "a day"}, clear=True), \
             self.assertRaises(SystemExit) as ctx:
            get_session_ttl_s()
        self.assertIn("CONSOLE_SESSION_HOURS", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
