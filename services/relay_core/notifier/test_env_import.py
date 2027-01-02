"""Unit tests for the one-time import of env-defined notifiers."""

import contextlib
import os
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from unittest.mock import patch

from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers
from relay_core.notifier.env_import import load_records_at_startup, records_from_env
from relay_core.notifier.webhook.notifier import WebhookNotifier
from relay_core.notifier.webhook.record import WebhookRecord
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

_KRAKEN = RelayId("kraken")

_IBKR = RelayId("ibkr")

_OWNER = OwnerId("a" * 32)
_OTHER_OWNER = OwnerId("b" * 32)

_NOW = "2026-01-01T00:00:00Z"

_URL = "https://example.com/hook"


@contextlib.contextmanager
def _env(values: dict[str, str]) -> Iterator[None]:
    """Replace the whole environment, so no real notifier var leaks in."""
    with patch.dict(os.environ, values, clear=True):
        yield


def _webhook(notifier: object) -> WebhookNotifier:
    return cast(WebhookNotifier, notifier)


class TestRecordsFromEnv(unittest.TestCase):
    def test_generic_config_becomes_one_notifier_for_all_relays(self) -> None:
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": _URL,
            "WEBHOOK_SECRET": "generic-secret",
        }
        with _env(env):
            records = records_from_env(["ibkr", "kraken"], now=_NOW, owner_id=_OWNER)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertIsNone(record.relays)
        self.assertEqual(record.name, "Webhook")
        self.assertTrue(record.enabled)
        self.assertEqual(record.settings.url, _URL)
        self.assertEqual(record.secrets.secret, "generic-secret")

    def test_relay_specific_override_is_scoped_to_that_relay(self) -> None:
        """ibkr overrides the destination; kraken keeps the generic one."""
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": "https://example.com/generic",
            "WEBHOOK_SECRET": "generic-secret",
            "IBKR_TARGET_WEBHOOK_URL": "https://example.com/ibkr",
        }
        with _env(env):
            records = records_from_env(["ibkr", "kraken"], now=_NOW, owner_id=_OWNER)
        by_scope = {tuple(r.relays or ()): r for r in records}
        self.assertEqual(set(by_scope), {(_KRAKEN,), (_IBKR,)})
        self.assertEqual(by_scope[_KRAKEN,].settings.url, "https://example.com/generic")
        self.assertEqual(by_scope[_IBKR,].settings.url, "https://example.com/ibkr")
        # Per-variable fallback: ibkr's secret still comes from the generic var.
        self.assertEqual(by_scope[_IBKR,].secrets.secret, "generic-secret")
        self.assertEqual(by_scope[_IBKR,].name, "Webhook (ibkr)")

    def test_every_relay_overriding_leaves_no_all_relays_notifier(self) -> None:
        env = {
            "IBKR_NOTIFIERS": "webhook",
            "IBKR_TARGET_WEBHOOK_URL": "https://example.com/ibkr",
            "IBKR_WEBHOOK_SECRET": "ibkr-secret",
        }
        with _env(env):
            records = records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)
        self.assertEqual([r.relays for r in records], [["ibkr"]])

    def test_single_relay_prefixed_var_makes_that_relay_specific(self) -> None:
        """One relay-prefixed var is enough: kraken overrides only the secret
        and inherits the rest, so it needs its own notifier."""
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": _URL,
            "WEBHOOK_SECRET": "generic-secret",
            "KRAKEN_WEBHOOK_SECRET": "kraken-secret",
        }
        with _env(env):
            records = records_from_env(["ibkr", "kraken"], now=_NOW, owner_id=_OWNER)
        by_scope = {tuple(r.relays or ()): r for r in records}
        self.assertEqual(by_scope[_IBKR,].secrets.secret, "generic-secret")
        self.assertEqual(by_scope[_KRAKEN,].secrets.secret, "kraken-secret")

    def test_no_notifiers_configured_imports_nothing(self) -> None:
        with _env({}):
            self.assertEqual(records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER), [])

    def test_no_relays_imports_the_generic_config(self) -> None:
        env = {"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s"}
        with _env(env):
            records = records_from_env([], now=_NOW, owner_id=_OWNER)
        self.assertEqual(len(records), 1)
        self.assertIsNone(records[0].relays)

    def test_custom_header_is_imported(self) -> None:
        env = {
            "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s",
            "WEBHOOK_HEADER_NAME": "X-Custom", "WEBHOOK_HEADER_VALUE": "header-token",
        }
        with _env(env):
            record = records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)[0]
        self.assertEqual(record.settings.headerName, "X-Custom")
        self.assertEqual(record.secrets.headerValue, "header-token")

    def test_header_value_without_a_name_is_dropped(self) -> None:
        env = {
            "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s",
            "WEBHOOK_HEADER_VALUE": "orphan",
        }
        with _env(env):
            record = records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)[0]
        self.assertIsNone(record.settings.headerName)
        self.assertIsNone(record.secrets.headerValue)

    def test_debug_inbox_without_a_target_records_the_inbox_url(self) -> None:
        """Valid env today: DEBUG_WEBHOOK_PATH set and no TARGET_WEBHOOK_URL."""
        env = {"NOTIFIERS": "webhook", "WEBHOOK_SECRET": "s", "DEBUG_WEBHOOK_PATH": "abc"}
        with _env(env):
            record = records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)[0]
        self.assertEqual(record.settings.url, "http://debug:9000/debug/webhook/abc")

    def test_debug_inbox_does_not_replace_a_configured_target(self) -> None:
        env = {
            "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s",
            "DEBUG_WEBHOOK_PATH": "abc",
        }
        with _env(env):
            record = records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)[0]
        self.assertEqual(record.settings.url, _URL)

    def test_suffixed_vars_are_not_imported(self) -> None:
        env = {
            "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s",
            "TARGET_WEBHOOK_URL_2": "https://example.com/second", "WEBHOOK_SECRET_2": "s2",
        }
        with _env(env):
            records = records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)
        self.assertEqual([r.settings.url for r in records], [_URL])

    def test_incomplete_env_fails_fast(self) -> None:
        with _env({"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL}), \
             self.assertRaises(SystemExit) as ctx:
            records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)
        self.assertIn("WEBHOOK_SECRET", str(ctx.exception))

    def test_unknown_notifier_fails_fast(self) -> None:
        with _env({"NOTIFIERS": "carrier-pigeon"}), self.assertRaises(SystemExit):
            records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)

    def test_unstorable_env_value_fails_fast_without_echoing_secrets(self) -> None:
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": "example.com/no-scheme",
            "WEBHOOK_SECRET": "do-not-print-me",
        }
        with _env(env), self.assertRaises(SystemExit) as ctx:
            records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)
        message = str(ctx.exception)
        self.assertIn("url", message)
        self.assertIn("http", message)
        self.assertNotIn("do-not-print-me", message)
        self.assertIsNone(ctx.exception.__cause__)

    def test_unreadable_env_address_fails_fast_without_echoing_it(self) -> None:
        """Python's own error for such a host quotes the user and the password."""
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": "https://bob:PASSWORD@ex\u2100mple.com/hook/PATHTOKEN",
            "WEBHOOK_SECRET": "s",
        }
        with _env(env), self.assertRaises(SystemExit) as ctx:
            records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)
        message = str(ctx.exception)
        self.assertIn("url", message)
        self.assertIn("host", message)
        self.assertNotIn("bob", message)
        self.assertNotIn("PASSWORD", message)
        self.assertNotIn("PATHTOKEN", message)

    def test_unsendable_env_header_value_fails_fast_without_echoing_it(self) -> None:
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": _URL,
            "WEBHOOK_SECRET": "s",
            "WEBHOOK_HEADER_NAME": "Authorization",
            "WEBHOOK_HEADER_VALUE": "Bearer café-token",
        }
        with _env(env), self.assertRaises(SystemExit) as ctx:
            records_from_env(["ibkr"], now=_NOW, owner_id=_OWNER)
        message = str(ctx.exception)
        self.assertIn("headerValue", message)
        self.assertIn("ASCII", message)
        self.assertNotIn("café-token", message)

    def test_each_record_gets_its_own_id(self) -> None:
        env = {
            "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s",
            "IBKR_TARGET_WEBHOOK_URL": "https://example.com/ibkr",
        }
        with _env(env):
            records = records_from_env(["ibkr", "kraken"], now=_NOW, owner_id=_OWNER)
        self.assertEqual(len({r.id for r in records}), 2)


class TestLoadRecordsAtStartup(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "console.sqlite")

    def test_first_boot_imports_env_notifiers(self) -> None:
        env = {"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s"}
        with _env(env):
            records = load_records_at_startup(["ibkr"], _OWNER, self.db_path)
        self.assertEqual(
            [r.settings.url for r in records if isinstance(r, WebhookRecord)], [_URL],
        )
        self.assertEqual([r.owner_id for r in records], [_OWNER])
        with connect(self.db_path) as conn:
            self.assertEqual(len(OwnedNotifiers(conn, _OWNER).list_notifiers()), 1)
            self.assertEqual(OwnedNotifiers(conn, _OTHER_OWNER).list_notifiers(), [])

    def test_import_runs_once_and_the_store_wins_afterwards(self) -> None:
        first = {"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s"}
        with _env(first):
            imported = load_records_at_startup(["ibkr"], _OWNER, self.db_path)

        changed = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": "https://example.com/changed-in-env",
            "WEBHOOK_SECRET": "changed",
        }
        with _env(changed), self.assertLogs("notifier.env_import", level="WARNING") as logs:
            again = load_records_at_startup(["ibkr"], _OWNER, self.db_path)

        self.assertEqual(again, imported)
        warning = "\n".join(logs.output)
        self.assertIn("TARGET_WEBHOOK_URL", warning)
        self.assertIn("WEBHOOK_SECRET", warning)
        # Names only — never the values.
        self.assertNotIn("changed-in-env", warning)

    def test_ignored_relay_prefixed_vars_are_named(self) -> None:
        with _env({}):
            load_records_at_startup(["ibkr"], _OWNER, self.db_path)
        with _env({"IBKR_WEBHOOK_SECRET": "x"}), \
             self.assertLogs("notifier.env_import", level="WARNING") as logs:
            load_records_at_startup(["ibkr"], _OWNER, self.db_path)
        self.assertIn("IBKR_WEBHOOK_SECRET", "\n".join(logs.output))

    def test_no_warning_when_no_notifier_env_var_is_left(self) -> None:
        with _env({}):
            load_records_at_startup(["ibkr"], _OWNER, self.db_path)
            with self.assertNoLogs("notifier.env_import", level="WARNING"):
                load_records_at_startup(["ibkr"], _OWNER, self.db_path)

    def test_dry_run_env_seeds_an_empty_store_that_stays_empty(self) -> None:
        """NOTIFIERS empty at first boot = dry-run; adding env vars later
        must not resurrect an import."""
        with _env({}):
            self.assertEqual(load_records_at_startup(["ibkr"], _OWNER, self.db_path), [])
        env = {"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s"}
        with _env(env):
            self.assertEqual(load_records_at_startup(["ibkr"], _OWNER, self.db_path), [])

    def test_failed_import_does_not_mark_the_store_seeded(self) -> None:
        """A broken env on first boot must be retried after it is fixed."""
        with _env({"NOTIFIERS": "webhook"}), self.assertRaises(SystemExit):
            load_records_at_startup(["ibkr"], _OWNER, self.db_path)
        env = {"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s"}
        with _env(env):
            self.assertEqual(len(load_records_at_startup(["ibkr"], _OWNER, self.db_path)), 1)

    def test_corrupt_store_fails_fast(self) -> None:
        with _env({}):
            load_records_at_startup(["ibkr"], _OWNER, self.db_path)
        with connect(self.db_path) as conn:
            OwnedNotifiers(conn, _OWNER).insert_notifier(NotifierRow(
                id="bad", owner_id=_OWNER, type="telegraph", name="x", enabled=True,
                relays=None, settings_json="{}", secrets_json="{}",
                created_at=_NOW, updated_at=_NOW,
                turned_on_at=None, relayport_pause=None,
            ))
        with _env({}), self.assertRaises(SystemExit) as ctx:
            load_records_at_startup(["ibkr"], _OWNER, self.db_path)
        self.assertIn("corrupted", str(ctx.exception))
        self.assertIn("telegraph", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
