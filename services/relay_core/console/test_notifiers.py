"""Unit tests for typed notifier records: env import, views, reload, test-send."""

import contextlib
import dataclasses
import json
import os
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import httpx

from relay_core import BrokerRelay
from relay_core.console.models import (
    WebhookNotifierCreate,
    WebhookNotifierPatch,
    WebhookSecrets,
    WebhookSettings,
)
from relay_core.console.notifiers import (
    WebhookRecord,
    apply_notifiers,
    apply_patch,
    build_notifier,
    load_records_at_startup,
    notifiers_for_relay,
    paused_notifiers_for_relay,
    record_from_create,
    record_from_row,
    records_from_env,
    row_from_record,
    send_test,
    to_view,
)
from relay_core.console.store import (
    NotifierRow,
    StoreCorruptError,
    connect,
    list_notifiers,
)
from relay_core.deliveries.recorder import PausedNotifier
from relay_core.notifier.webhook import WebhookNotifier
from shared import RelayName

_NOW = "2026-01-01T00:00:00Z"
_LONG_SECRET = "0123456789abcdef-signing-key"
_URL = "https://example.com/hook"


def _record(**overrides: Any) -> WebhookRecord:
    base = WebhookRecord(
        id="n1",
        name="Prod hook",
        enabled=True,
        relays=None,
        settings=WebhookSettings(url=_URL),
        secrets=WebhookSecrets(secret=_LONG_SECRET),
        created_at=_NOW,
        updated_at=_NOW,
    )
    return dataclasses.replace(base, **overrides)


@contextlib.contextmanager
def _env(values: dict[str, str]) -> Iterator[None]:
    """Replace the whole environment, so no real notifier var leaks in."""
    with patch.dict(os.environ, values, clear=True):
        yield


def _webhook(notifier: object) -> WebhookNotifier:
    return cast(WebhookNotifier, notifier)


# ── Env import ───────────────────────────────────────────────────────


class TestRecordsFromEnv(unittest.TestCase):
    def test_generic_config_becomes_one_notifier_for_all_relays(self) -> None:
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": _URL,
            "WEBHOOK_SECRET": "generic-secret",
        }
        with _env(env):
            records = records_from_env(["ibkr", "kraken"], now=_NOW)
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
            records = records_from_env(["ibkr", "kraken"], now=_NOW)
        by_scope = {tuple(r.relays or ()): r for r in records}
        self.assertEqual(set(by_scope), {("kraken",), ("ibkr",)})
        self.assertEqual(by_scope["kraken",].settings.url, "https://example.com/generic")
        self.assertEqual(by_scope["ibkr",].settings.url, "https://example.com/ibkr")
        # Per-variable fallback: ibkr's secret still comes from the generic var.
        self.assertEqual(by_scope["ibkr",].secrets.secret, "generic-secret")
        self.assertEqual(by_scope["ibkr",].name, "Webhook (ibkr)")

    def test_every_relay_overriding_leaves_no_all_relays_notifier(self) -> None:
        env = {
            "IBKR_NOTIFIERS": "webhook",
            "IBKR_TARGET_WEBHOOK_URL": "https://example.com/ibkr",
            "IBKR_WEBHOOK_SECRET": "ibkr-secret",
        }
        with _env(env):
            records = records_from_env(["ibkr"], now=_NOW)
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
            records = records_from_env(["ibkr", "kraken"], now=_NOW)
        by_scope = {tuple(r.relays or ()): r for r in records}
        self.assertEqual(by_scope["ibkr",].secrets.secret, "generic-secret")
        self.assertEqual(by_scope["kraken",].secrets.secret, "kraken-secret")

    def test_no_notifiers_configured_imports_nothing(self) -> None:
        with _env({}):
            self.assertEqual(records_from_env(["ibkr"], now=_NOW), [])

    def test_no_relays_imports_the_generic_config(self) -> None:
        env = {"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s"}
        with _env(env):
            records = records_from_env([], now=_NOW)
        self.assertEqual(len(records), 1)
        self.assertIsNone(records[0].relays)

    def test_custom_header_is_imported(self) -> None:
        env = {
            "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s",
            "WEBHOOK_HEADER_NAME": "X-Custom", "WEBHOOK_HEADER_VALUE": "header-token",
        }
        with _env(env):
            record = records_from_env(["ibkr"], now=_NOW)[0]
        self.assertEqual(record.settings.headerName, "X-Custom")
        self.assertEqual(record.secrets.headerValue, "header-token")

    def test_header_value_without_a_name_is_dropped(self) -> None:
        env = {
            "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s",
            "WEBHOOK_HEADER_VALUE": "orphan",
        }
        with _env(env):
            record = records_from_env(["ibkr"], now=_NOW)[0]
        self.assertIsNone(record.settings.headerName)
        self.assertIsNone(record.secrets.headerValue)

    def test_debug_inbox_without_a_target_records_the_inbox_url(self) -> None:
        """Valid env today: DEBUG_WEBHOOK_PATH set and no TARGET_WEBHOOK_URL."""
        env = {"NOTIFIERS": "webhook", "WEBHOOK_SECRET": "s", "DEBUG_WEBHOOK_PATH": "abc"}
        with _env(env):
            record = records_from_env(["ibkr"], now=_NOW)[0]
        self.assertEqual(record.settings.url, "http://debug:9000/debug/webhook/abc")

    def test_debug_inbox_does_not_replace_a_configured_target(self) -> None:
        env = {
            "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s",
            "DEBUG_WEBHOOK_PATH": "abc",
        }
        with _env(env):
            record = records_from_env(["ibkr"], now=_NOW)[0]
        self.assertEqual(record.settings.url, _URL)

    def test_suffixed_vars_are_not_imported(self) -> None:
        env = {
            "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s",
            "TARGET_WEBHOOK_URL_2": "https://example.com/second", "WEBHOOK_SECRET_2": "s2",
        }
        with _env(env):
            records = records_from_env(["ibkr"], now=_NOW)
        self.assertEqual([r.settings.url for r in records], [_URL])

    def test_incomplete_env_fails_fast(self) -> None:
        with _env({"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL}), \
             self.assertRaises(SystemExit) as ctx:
            records_from_env(["ibkr"], now=_NOW)
        self.assertIn("WEBHOOK_SECRET", str(ctx.exception))

    def test_unknown_notifier_fails_fast(self) -> None:
        with _env({"NOTIFIERS": "carrier-pigeon"}), self.assertRaises(SystemExit):
            records_from_env(["ibkr"], now=_NOW)

    def test_unstorable_env_value_fails_fast_without_echoing_secrets(self) -> None:
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": "example.com/no-scheme",
            "WEBHOOK_SECRET": "do-not-print-me",
        }
        with _env(env), self.assertRaises(SystemExit) as ctx:
            records_from_env(["ibkr"], now=_NOW)
        message = str(ctx.exception)
        self.assertIn("url", message)
        self.assertIn("http", message)
        self.assertNotIn("do-not-print-me", message)
        self.assertIsNone(ctx.exception.__cause__)

    def test_unsendable_env_header_value_fails_fast_without_echoing_it(self) -> None:
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": _URL,
            "WEBHOOK_SECRET": "s",
            "WEBHOOK_HEADER_NAME": "Authorization",
            "WEBHOOK_HEADER_VALUE": "Bearer café-token",
        }
        with _env(env), self.assertRaises(SystemExit) as ctx:
            records_from_env(["ibkr"], now=_NOW)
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
            records = records_from_env(["ibkr", "kraken"], now=_NOW)
        self.assertEqual(len({r.id for r in records}), 2)


class TestLoadRecordsAtStartup(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "console.db")

    def test_first_boot_imports_env_notifiers(self) -> None:
        env = {"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s"}
        with _env(env):
            records = load_records_at_startup(["ibkr"], self.db_path)
        self.assertEqual([r.settings.url for r in records], [_URL])
        with connect(self.db_path) as conn:
            self.assertEqual(len(list_notifiers(conn)), 1)

    def test_import_runs_once_and_the_store_wins_afterwards(self) -> None:
        first = {"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s"}
        with _env(first):
            imported = load_records_at_startup(["ibkr"], self.db_path)

        changed = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": "https://example.com/changed-in-env",
            "WEBHOOK_SECRET": "changed",
        }
        with _env(changed), self.assertLogs("console.notifiers", level="WARNING") as logs:
            again = load_records_at_startup(["ibkr"], self.db_path)

        self.assertEqual(again, imported)
        warning = "\n".join(logs.output)
        self.assertIn("TARGET_WEBHOOK_URL", warning)
        self.assertIn("WEBHOOK_SECRET", warning)
        # Names only — never the values.
        self.assertNotIn("changed-in-env", warning)

    def test_ignored_relay_prefixed_vars_are_named(self) -> None:
        with _env({}):
            load_records_at_startup(["ibkr"], self.db_path)
        with _env({"IBKR_WEBHOOK_SECRET": "x"}), \
             self.assertLogs("console.notifiers", level="WARNING") as logs:
            load_records_at_startup(["ibkr"], self.db_path)
        self.assertIn("IBKR_WEBHOOK_SECRET", "\n".join(logs.output))

    def test_no_warning_when_no_notifier_env_var_is_left(self) -> None:
        with _env({}):
            load_records_at_startup(["ibkr"], self.db_path)
            with self.assertNoLogs("console.notifiers", level="WARNING"):
                load_records_at_startup(["ibkr"], self.db_path)

    def test_dry_run_env_seeds_an_empty_store_that_stays_empty(self) -> None:
        """NOTIFIERS empty at first boot = dry-run; adding env vars later
        must not resurrect an import."""
        with _env({}):
            self.assertEqual(load_records_at_startup(["ibkr"], self.db_path), [])
        env = {"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s"}
        with _env(env):
            self.assertEqual(load_records_at_startup(["ibkr"], self.db_path), [])

    def test_failed_import_does_not_mark_the_store_seeded(self) -> None:
        """A broken env on first boot must be retried after it is fixed."""
        with _env({"NOTIFIERS": "webhook"}), self.assertRaises(SystemExit):
            load_records_at_startup(["ibkr"], self.db_path)
        env = {"NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": _URL, "WEBHOOK_SECRET": "s"}
        with _env(env):
            self.assertEqual(len(load_records_at_startup(["ibkr"], self.db_path)), 1)

    def test_corrupt_store_fails_fast(self) -> None:
        with _env({}):
            load_records_at_startup(["ibkr"], self.db_path)
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO notifiers VALUES"
                " ('bad', 'telegraph', 'x', 1, NULL, '{}', '{}', ?, ?)", (_NOW, _NOW),
            )
            conn.commit()
        with _env({}), self.assertRaises(SystemExit) as ctx:
            load_records_at_startup(["ibkr"], self.db_path)
        self.assertIn("corrupted", str(ctx.exception))
        self.assertIn("telegraph", str(ctx.exception))


# ── Row ⇄ record ─────────────────────────────────────────────────────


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

    def test_unknown_relay_in_scope_is_corrupt(self) -> None:
        row = NotifierRow(
            id="n1", type="webhook", name="x", enabled=True, relays=["atlantis"],
            settings_json=WebhookSettings(url=_URL).model_dump_json(),
            secrets_json=WebhookSecrets(secret="s").model_dump_json(),
            created_at=_NOW, updated_at=_NOW,
        )
        with self.assertRaises(StoreCorruptError):
            record_from_row(row)


# ── API payloads ─────────────────────────────────────────────────────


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
        record = record_from_create(_create(relays=["kraken"]), notifier_id="abc", now=_NOW)
        self.assertEqual(record.id, "abc")
        self.assertEqual(record.relays, ["kraken"])
        self.assertEqual(record.created_at, _NOW)
        self.assertEqual(record.updated_at, _NOW)

    def test_header_value_without_header_name_is_not_stored(self) -> None:
        payload = _create(secrets={"secret": _LONG_SECRET, "headerValue": "orphan"})
        record = record_from_create(payload, notifier_id="abc", now=_NOW)
        self.assertIsNone(record.secrets.headerValue)


class TestApplyPatch(unittest.TestCase):
    def _patch(self, body: dict[str, object]) -> WebhookNotifierPatch:
        return WebhookNotifierPatch.model_validate(body)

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


# ── Views ────────────────────────────────────────────────────────────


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


# ── Building notifiers and live reload ───────────────────────────────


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


class TestNotifiersForRelay(unittest.TestCase):
    def test_all_relays_scope_applies_everywhere(self) -> None:
        with _env({}):
            self.assertEqual(len(notifiers_for_relay([_record()], "ibkr")), 1)
            self.assertEqual(len(notifiers_for_relay([_record()], "kraken")), 1)

    def test_scoped_notifier_applies_only_to_its_relays(self) -> None:
        records = [_record(relays=["kraken"])]
        with _env({}):
            self.assertEqual(notifiers_for_relay(records, "ibkr"), [])
            self.assertEqual(len(notifiers_for_relay(records, "kraken")), 1)

    def test_disabled_notifier_is_skipped(self) -> None:
        with _env({}):
            self.assertEqual(notifiers_for_relay([_record(enabled=False)], "ibkr"), [])

    def test_order_follows_the_records(self) -> None:
        records = [
            _record(id="a", settings=WebhookSettings(url="https://example.com/a")),
            _record(id="b", settings=WebhookSettings(url="https://example.com/b")),
        ]
        with _env({}):
            built = notifiers_for_relay(records, "ibkr")
        self.assertEqual([n.instance_label for n in built], ["a", "b"])


class TestPausedNotifiersForRelay(unittest.TestCase):
    def test_lists_only_disabled_notifiers_in_scope(self) -> None:
        records = [
            _record(id="on"),
            _record(id="off-all", name="Sheet", enabled=False),
            _record(id="off-kraken", enabled=False, relays=["kraken"]),
        ]
        self.assertEqual(
            paused_notifiers_for_relay(records, "ibkr"),
            [PausedNotifier(id="off-all", name="Sheet")],
        )
        self.assertEqual(
            [p.id for p in paused_notifiers_for_relay(records, "kraken")],
            ["off-all", "off-kraken"],
        )


def _relay(name: str) -> BrokerRelay:
    return BrokerRelay(name=cast(RelayName, name), notifiers=[])


class TestApplyNotifiers(unittest.TestCase):
    def test_each_relay_gets_its_scoped_notifiers(self) -> None:
        ibkr, kraken = _relay("ibkr"), _relay("kraken")
        records = [_record(id="all"), _record(id="k", relays=["kraken"])]
        with _env({}):
            apply_notifiers([ibkr, kraken], records)
        self.assertEqual([n.instance_label for n in ibkr.notifiers], ["all"])
        self.assertEqual([n.instance_label for n in kraken.notifiers], ["all", "k"])

    def test_previous_list_is_replaced_not_mutated(self) -> None:
        """A poll cycle holding the old list must finish with it unchanged."""
        relay = _relay("ibkr")
        in_flight = relay.notifiers
        with _env({}):
            apply_notifiers([relay], [_record()])
        self.assertEqual(in_flight, [])
        self.assertIsNot(relay.notifiers, in_flight)
        self.assertEqual(len(relay.notifiers), 1)

    def test_paused_notifiers_are_swapped_with_the_active_ones(self) -> None:
        relay = _relay("ibkr")
        in_flight = relay.paused_notifiers
        records = [_record(id="on"), _record(id="off", name="Sheet", enabled=False)]
        with _env({}):
            apply_notifiers([relay], records)
        self.assertEqual(relay.paused_notifiers, [PausedNotifier(id="off", name="Sheet")])
        self.assertEqual(in_flight, [])
        self.assertIsNot(relay.paused_notifiers, in_flight)
        with _env({}):
            apply_notifiers([relay], [_record(id="on")])
        self.assertEqual(relay.paused_notifiers, [])

    def test_removing_every_notifier_empties_the_relay(self) -> None:
        relay = _relay("ibkr")
        with _env({}):
            apply_notifiers([relay], [_record()])
            apply_notifiers([relay], [])
        self.assertEqual(relay.notifiers, [])

    def test_a_build_failure_leaves_every_relay_untouched(self) -> None:
        ibkr, kraken = _relay("ibkr"), _relay("kraken")
        with _env({}):
            apply_notifiers([ibkr, kraken], [_record(id="old")])
        before_ibkr, before_kraken = ibkr.notifiers, kraken.notifiers

        real_build = build_notifier
        calls = {"n": 0}

        def flaky(record: WebhookRecord) -> object:
            calls["n"] += 1
            if calls["n"] == 2:  # fails while building the second relay's list
                raise RuntimeError("boom")
            return real_build(record)

        with _env({}), patch("relay_core.console.notifiers.build_notifier", side_effect=flaky), \
             self.assertRaises(RuntimeError):
            apply_notifiers([ibkr, kraken], [_record(id="new")])

        self.assertIs(ibkr.notifiers, before_ibkr)
        self.assertIs(kraken.notifiers, before_kraken)


# ── Test delivery ────────────────────────────────────────────────────


class TestSendTest(unittest.TestCase):
    @patch("relay_core.notifier.webhook.httpx.post")
    def test_success(self, mock_post: MagicMock) -> None:
        mock_post.return_value = MagicMock(status_code=200)
        with _env({}):
            result = send_test(_record(), "ibkr")
        self.assertTrue(result.ok)
        self.assertEqual(result.detail, "Delivered")
        self.assertGreaterEqual(result.durationMs, 0)

    @patch("relay_core.notifier.webhook.httpx.post")
    def test_payload_is_marked_and_carries_no_trades(self, mock_post: MagicMock) -> None:
        """A receiver that books trades must have nothing to book."""
        mock_post.return_value = MagicMock(status_code=200)
        with _env({}):
            send_test(_record(), "kraken")
        self.assertEqual(mock_post.call_args.args[0], _URL)
        body = json.loads(mock_post.call_args.kwargs["content"])
        self.assertEqual(body["relay"], "kraken")
        self.assertEqual(body["type"], "trades")
        self.assertEqual(body["data"], [])
        self.assertEqual(len(body["errors"]), 1)
        self.assertIn("test delivery", body["errors"][0])
        self.assertIn("X-Signature-256", mock_post.call_args.kwargs["headers"])

    @patch("relay_core.notifier.webhook.httpx.post")
    def test_http_rejection_reports_status_and_safe_context(self, mock_post: MagicMock) -> None:
        request = httpx.Request("POST", _URL)
        response = httpx.Response(401, json={"error": "bad signature"}, request=request)
        mock_post.return_value = response
        with _env({}):
            result = send_test(_record(), "ibkr")
        self.assertFalse(result.ok)
        self.assertIn("HTTP 401", result.detail)
        self.assertIn("bad signature", result.detail)
        self.assertNotIn(_URL, result.detail)
        self.assertNotIn(_LONG_SECRET, result.detail)

    @patch("relay_core.notifier.webhook.httpx.post")
    def test_transport_error_reports_type_without_the_url(self, mock_post: MagicMock) -> None:
        mock_post.side_effect = httpx.ConnectError(f"cannot connect to {_URL}?token=SECRET")
        with _env({}):
            result = send_test(_record(), "ibkr")
        self.assertFalse(result.ok)
        self.assertIn("ConnectError", result.detail)
        self.assertNotIn("SECRET", result.detail)
        self.assertNotIn("example.com", result.detail)

    @patch("relay_core.notifier.webhook.httpx.post")
    def test_unexpected_error_is_reported_generically(self, mock_post: MagicMock) -> None:
        mock_post.side_effect = RuntimeError("internal detail /app/secret/path")
        with _env({}), self.assertLogs("console.notifiers", level="ERROR"):
            result = send_test(_record(), "ibkr")
        self.assertFalse(result.ok)
        self.assertNotIn("internal detail", result.detail)

    @patch("relay_core.notifier.send_alert")
    @patch("relay_core.notifier.webhook.httpx.post")
    def test_a_failed_test_sends_no_alert_email(
        self, mock_post: MagicMock, mock_alert: MagicMock,
    ) -> None:
        mock_post.side_effect = httpx.ConnectError("down")
        with _env({}):
            send_test(_record(), "ibkr")
        mock_alert.assert_not_called()


if __name__ == "__main__":
    unittest.main()
