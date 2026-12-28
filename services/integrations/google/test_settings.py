"""Unit tests for the env getter of the Google OAuth client."""

import os
import unittest
from unittest.mock import patch

from integrations.google.settings import GoogleClient, get_google_client

_BOTH = {"GOOGLE_OAUTH_CLIENT_ID": "id", "GOOGLE_OAUTH_CLIENT_SECRET": "secret-value"}


class TestGetGoogleClient(unittest.TestCase):
    def _get(self, **env: str) -> GoogleClient | None:
        with patch.dict(os.environ, env, clear=True):
            return get_google_client()

    def test_none_when_neither_is_set(self) -> None:
        self.assertIsNone(self._get())
        self.assertIsNone(self._get(GOOGLE_OAUTH_CLIENT_ID=" ", GOOGLE_OAUTH_CLIENT_SECRET=""))

    def test_both(self) -> None:
        client = self._get(**_BOTH)
        self.assertEqual(client, GoogleClient("id", "secret-value"))
        self.assertNotIn("secret-value", repr(client))

    def test_half_a_client_stops_and_names_the_missing_one(self) -> None:
        for missing in _BOTH:
            with self.subTest(missing=missing), self.assertRaises(SystemExit) as ctx:
                self._get(**{**_BOTH, missing: " "})
            self.assertTrue(str(ctx.exception).startswith(f"{missing} is missing"))
            self.assertNotIn("secret-value", str(ctx.exception))
