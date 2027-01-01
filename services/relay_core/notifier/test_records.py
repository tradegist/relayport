"""Unit tests for stored notifier records (row conversion, notifier instance)."""

import contextlib
import dataclasses
import json
import os
import unittest
from collections.abc import Iterator
from typing import Any, cast, get_args
from unittest.mock import patch

from relay_core.console_db.notifiers import NotifierRow, StoreCorruptError
from relay_core.notifier.base_record import NotifierType, TradeQueueSettings
from relay_core.notifier.google_sheet.test_support import make_record as make_sheet_record
from relay_core.notifier.queued_notifier import QueuedNotifier
from relay_core.notifier.records import (
    NotifierRecord,
    build_notifier,
    record_from_row,
    row_from_record,
)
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


class TestRowConversion(unittest.TestCase):
    def test_roundtrip(self) -> None:
        record = _record(
            relays=["ibkr"],
            settings=WebhookSettings(url=_URL, headerName="X-Custom"),
            secrets=WebhookSecrets(secret=_LONG_SECRET, headerValue="token"),
        )
        self.assertEqual(record_from_row(row_from_record(record)), record)

    def test_unknown_type_is_corrupt(self) -> None:
        row = dataclasses.replace(row_from_record(_record()), type="telegraph")
        with self.assertRaises(StoreCorruptError):
            record_from_row(row)

    def test_invalid_stored_settings_never_leak_the_secret(self) -> None:
        """Pydantic's error text echoes the input — it must not be chained."""
        row = dataclasses.replace(
            row_from_record(_record()),
            secrets_json=json.dumps({"secret": _LONG_SECRET, "surprise": "x"}),
        )
        with self.assertRaises(StoreCorruptError) as ctx:
            record_from_row(row)
        self.assertNotIn(_LONG_SECRET, str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)

    def test_scope_naming_a_relay_that_does_not_run_is_kept(self) -> None:
        """A relay taken out of RELAYS for a while must not make its notifiers unreadable."""
        row = NotifierRow(
            id="n1", owner_id=_OWNER, type="webhook", name="x", enabled=True,
            relays=["ibkr", "not-running"],
            settings_json=WebhookSettings(url=_URL).model_dump_json(),
            secrets_json=WebhookSecrets(secret="s").model_dump_json(),
            created_at=_NOW, updated_at=_NOW,
            turned_on_at=None, relayport_pause=None,
        )
        self.assertEqual(record_from_row(row).relays, ["ibkr", "not-running"])


class TestBuildNotifier(unittest.TestCase):
    def test_builds_webhook_from_record(self) -> None:
        record = _record(
            settings=WebhookSettings(url=_URL, headerName="X-Custom"),
            secrets=WebhookSecrets(secret=_LONG_SECRET, headerValue="token"),
        )
        with _env({}):
            notifier = _webhook(build_notifier(record))
        self.assertEqual(notifier._url, _URL)
        self.assertEqual(notifier._secret, _LONG_SECRET)
        self.assertEqual(notifier._header_name, "X-Custom")
        self.assertEqual(notifier._header_value, "token")
        # Alerts identify a console notifier by id (cooldown key) and name.
        self.assertEqual(notifier.instance_label, "n1")
        self.assertEqual(notifier.display_name, "Prod hook")

    def test_debug_inbox_overrides_stored_destination(self) -> None:
        with _env({"DEBUG_WEBHOOK_PATH": "abc"}):
            notifier = _webhook(build_notifier(_record()))
        self.assertEqual(notifier._url, "http://debug:9000/debug/webhook/abc")


class TestTradeQueueSettings(unittest.TestCase):
    def test_record_of_every_type_says_what_its_built_notifier_says(self) -> None:
        """What reads the record instead of building it must get the same answer."""
        records: dict[NotifierType, NotifierRecord] = {
            "webhook": _record(),
            "google_sheet": make_sheet_record(owner_id=_OWNER, keep_unsent_days=3),
        }
        self.assertEqual(set(records), set(get_args(NotifierType)))
        for notifier_type, record in records.items():
            with self.subTest(notifier_type), _env({}):
                notifier = build_notifier(record)
                self.assertEqual(
                    record.trade_queue_settings,
                    TradeQueueSettings(
                        keep_unsent_days=notifier.keep_unsent_days,
                        saves_last_code_error=notifier.saves_last_code_error,
                    ) if isinstance(notifier, QueuedNotifier) else None,
                )


if __name__ == "__main__":
    unittest.main()
