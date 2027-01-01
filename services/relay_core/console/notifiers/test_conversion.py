"""Unit tests for the conversion between API notifier payloads and stored records."""

import contextlib
import dataclasses
import os
import unittest
from collections.abc import Iterator
from typing import Any, cast
from unittest.mock import MagicMock, patch

from relay_core.console.api import ApiError
from relay_core.console.models import WebhookNotifierCreate, WebhookNotifierPatch
from relay_core.console.notifiers.conversion import apply_patch, record_from_create, to_view
from relay_core.notifier.webhook.notifier import WebhookNotifier
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.notifier.webhook.settings import WebhookSecrets, WebhookSettings
from relay_core.owner_id import OwnerId

_NOW = "2026-01-01T00:00:00Z"

_OWNER = OwnerId("a" * 32)

_LONG_SECRET = "0123456789abcdef-signing-key"

_URL = "https://example.com/hook"


def _record(**overrides: Any) -> WebhookRecord:
    base = WebhookRecord(
        id="n1",
        owner_id=_OWNER,
        name="Prod hook",
        enabled=True,
        relays=None,
        settings=WebhookSettings(url=_URL),
        secrets=WebhookSecrets(secret=_LONG_SECRET),
        created_at=_NOW,
        updated_at=_NOW,
        turned_on_at=None, relayport_pause=None,
    )
    return dataclasses.replace(base, **overrides)


@contextlib.contextmanager
def _env(values: dict[str, str]) -> Iterator[None]:
    """Replace the whole environment, so no real notifier var leaks in."""
    with patch.dict(os.environ, values, clear=True):
        yield


def _webhook(notifier: object) -> WebhookNotifier:
    return cast(WebhookNotifier, notifier)


def _create(**overrides: object) -> WebhookNotifierCreate:
    body: dict[str, object] = {
        "type": "webhook",
        "name": "Prod hook",
        "enabled": True,
        "relays": None,
        "settings": {"url": _URL},
        "secrets": {"secret": _LONG_SECRET},
    }
    body.update(overrides)
    return WebhookNotifierCreate.model_validate(body)


class TestRecordFromCreate(unittest.TestCase):
    def test_builds_record(self) -> None:
        record = record_from_create(
            _create(relays=["kraken"]), notifier_id="abc", owner_id=_OWNER, now=_NOW,
        )
        self.assertEqual((record.id, record.owner_id), ("abc", _OWNER))
        self.assertEqual(record.relays, ["kraken"])
        self.assertEqual(record.created_at, _NOW)
        self.assertEqual(record.updated_at, _NOW)

    def test_header_value_without_header_name_is_not_stored(self) -> None:
        payload = _create(secrets={"secret": _LONG_SECRET, "headerValue": "orphan"})
        record = record_from_create(payload, notifier_id="abc", owner_id=_OWNER, now=_NOW)
        self.assertIsNone(record.secrets.headerValue)


class TestApplyPatch(unittest.TestCase):
    def _patch(self, body: dict[str, object]) -> WebhookNotifierPatch:
        return WebhookNotifierPatch.model_validate({"type": "webhook", **body})

    def test_empty_patch_changes_only_updated_at(self) -> None:
        record = _record(relays=["ibkr"])
        patched = apply_patch(record, self._patch({}), now="2026-06-01T00:00:00Z")
        self.assertEqual(
            dataclasses.replace(patched, updated_at=_NOW), record,
        )
        self.assertEqual(patched.updated_at, "2026-06-01T00:00:00Z")

    def test_name_and_enabled(self) -> None:
        patched = apply_patch(
            _record(), self._patch({"name": "Renamed", "enabled": False}), now=_NOW,
        )
        self.assertEqual(patched.name, "Renamed")
        self.assertFalse(patched.enabled)

    def test_omitted_relays_are_kept_but_null_means_all(self) -> None:
        record = _record(relays=["ibkr"])
        self.assertEqual(apply_patch(record, self._patch({}), now=_NOW).relays, ["ibkr"])
        self.assertIsNone(apply_patch(record, self._patch({"relays": None}), now=_NOW).relays)

    def test_omitted_secrets_are_kept(self) -> None:
        record = _record(
            settings=WebhookSettings(url=_URL, headerName="X-Custom"),
            secrets=WebhookSecrets(secret=_LONG_SECRET, headerValue="token"),
        )
        patched = apply_patch(
            record,
            self._patch({"settings": {"url": "https://example.com/new", "headerName": "X-Custom"}}),
            now=_NOW,
        )
        self.assertEqual(patched.settings.url, "https://example.com/new")
        self.assertEqual(patched.secrets, record.secrets)

    def test_secret_is_replaced_and_other_secret_kept(self) -> None:
        record = _record(
            settings=WebhookSettings(url=_URL, headerName="X-Custom"),
            secrets=WebhookSecrets(secret=_LONG_SECRET, headerValue="token"),
        )
        patched = apply_patch(
            record, self._patch({"secrets": {"secret": "rotated-secret"}}), now=_NOW,
        )
        self.assertEqual(patched.secrets.secret, "rotated-secret")
        self.assertEqual(patched.secrets.headerValue, "token")

    def test_null_clears_an_optional_secret(self) -> None:
        record = _record(
            settings=WebhookSettings(url=_URL, headerName="X-Custom"),
            secrets=WebhookSecrets(secret=_LONG_SECRET, headerValue="token"),
        )
        patched = apply_patch(
            record, self._patch({"secrets": {"headerValue": None}}), now=_NOW,
        )
        self.assertIsNone(patched.secrets.headerValue)
        self.assertEqual(patched.secrets.secret, _LONG_SECRET)

    def test_removing_the_header_name_drops_its_stored_value(self) -> None:
        record = _record(
            settings=WebhookSettings(url=_URL, headerName="X-Custom"),
            secrets=WebhookSecrets(secret=_LONG_SECRET, headerValue="token"),
        )
        patched = apply_patch(record, self._patch({"settings": {"url": _URL}}), now=_NOW)
        self.assertIsNone(patched.settings.headerName)
        self.assertIsNone(patched.secrets.headerValue)

    def test_id_and_created_at_are_immutable(self) -> None:
        patched = apply_patch(_record(), self._patch({"name": "x"}), now="2030-01-01T00:00:00Z")
        self.assertEqual(patched.id, "n1")
        self.assertEqual(patched.created_at, _NOW)


    def test_patch_of_another_type_is_refused(self) -> None:
        """Each type has its own fields: nothing of the patch may be applied."""
        patch_of_another_type = cast(WebhookNotifierPatch, MagicMock(type="another"))
        with self.assertRaises(ApiError) as raised:
            apply_patch(_record(), patch_of_another_type, now=_NOW)
        self.assertEqual(raised.exception.status, 400)
        self.assertEqual(
            raised.exception.fields, {"type": "The type of a notifier cannot change"},
        )


class TestToView(unittest.TestCase):
    def test_view_never_contains_secret_values(self) -> None:
        record = _record(
            settings=WebhookSettings(url=_URL, headerName="X-Custom"),
            secrets=WebhookSecrets(secret=_LONG_SECRET, headerValue="header-token-value-123"),
        )
        dumped = to_view(record).model_dump_json()
        self.assertNotIn(_LONG_SECRET, dumped)
        self.assertNotIn("header-token-value-123", dumped)

    def test_long_secret_gets_a_four_character_hint(self) -> None:
        view = to_view(_record())
        self.assertTrue(view.secrets.secret.isSet)
        self.assertEqual(view.secrets.secret.hint, _LONG_SECRET[-4:])

    def test_short_secret_gets_no_hint(self) -> None:
        """Four characters of a short secret would give too much of it away."""
        view = to_view(_record(secrets=WebhookSecrets(secret="short-secret")))
        self.assertTrue(view.secrets.secret.isSet)
        self.assertIsNone(view.secrets.secret.hint)

    def test_unset_optional_secret(self) -> None:
        view = to_view(_record())
        self.assertFalse(view.secrets.headerValue.isSet)
        self.assertIsNone(view.secrets.headerValue.hint)

    def test_carries_public_fields(self) -> None:
        view = to_view(_record(relays=["ibkr"], enabled=False))
        self.assertEqual(view.id, "n1")
        self.assertEqual(view.type, "webhook")
        self.assertEqual(view.settings.url, _URL)
        self.assertEqual(view.relays, ["ibkr"])
        self.assertFalse(view.enabled)
        self.assertEqual(view.createdAt, _NOW)


if __name__ == "__main__":
    unittest.main()
