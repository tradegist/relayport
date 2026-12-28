"""Unit tests for what Google sign-in needs from env."""

import os
import unittest
from unittest.mock import patch

from integrations.google.console.settings import (
    GoogleSignInSettings,
    get_google_sign_in_settings,
)

_CLIENT = {"GOOGLE_OAUTH_CLIENT_ID": "id", "GOOGLE_OAUTH_CLIENT_SECRET": "secret-value"}
_ADDRESS = {"CONSOLE_PUBLIC_URL": "https://trade.example.com"}


class TestGetGoogleSignInSettings(unittest.TestCase):
    def _get(self, **env: str) -> GoogleSignInSettings | None:
        with patch.dict(os.environ, env, clear=True):
            return get_google_sign_in_settings()

    def test_return_address(self) -> None:
        settings = self._get(**_CLIENT, **_ADDRESS)
        assert settings is not None
        self.assertEqual(
            settings.return_address, "https://trade.example.com/console/google/return",
        )
        self.assertNotIn("secret-value", repr(settings))

    def test_without_a_client_the_address_is_not_read(self) -> None:
        self.assertIsNone(self._get())
        self.assertIsNone(self._get(CONSOLE_PUBLIC_URL="not an address"))

    def test_a_client_needs_the_address(self) -> None:
        with self.assertRaisesRegex(SystemExit, "CONSOLE_PUBLIC_URL is required"):
            self._get(**_CLIENT)

    def test_half_a_client_stops(self) -> None:
        with self.assertRaisesRegex(SystemExit, "GOOGLE_OAUTH_CLIENT_SECRET is missing"):
            self._get(GOOGLE_OAUTH_CLIENT_ID="id", **_ADDRESS)
