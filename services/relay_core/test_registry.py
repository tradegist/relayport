"""Tests for the relay registry."""

import importlib
import os
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

from relay_core import BrokerRelay
from relay_core.console_db.connection import connect
from relay_core.dedup.hashed_book_trade_keys import hash_book_trade_key
from relay_core.deliveries.recorder import PausedNotifier
from relay_core.encryption.test_support import TEST_KEY
from relay_core.notifier.webhook.notifier import WebhookNotifier
from relay_core.owner_id import OwnerId
from relay_core.registry import (
    _VALID_RELAY_NAMES,
    _load_adapter,
    get_fake_fill_relay_names,
    get_relay_names,
    load_relays,
)
from relay_core.relay_id import RelayId
from shared import BuySell, Fill

# The admin, who owns every relay defined in env, and another user.
_ADMIN = OwnerId("a" * 32)
_OTHER_OWNER = OwnerId("b" * 32)

# ── Env var setup ────────────────────────────────────────────────────

_ORIG_ENV: dict[str, str | None] = {}
_TEST_ENV = {
    "RELAYS": "ibkr",
    "IBKR_FLEX_TOKEN": "test-token",
    "IBKR_FLEX_QUERY_ID": "123456",
    "IBKR_BRIDGE_WS_URL": "ws://bridge:5000/ibkr/ws/events",
    "IBKR_BRIDGE_API_TOKEN": "bridge-token",
    "IBKR_LISTENER_ENABLED": "true",
    "IBKR_ACCOUNT_TIMEZONE": "America/New_York",
}


def setUpModule() -> None:
    for key, val in _TEST_ENV.items():
        _ORIG_ENV[key] = os.environ.get(key)
        os.environ[key] = val


def tearDownModule() -> None:
    for key, orig in _ORIG_ENV.items():
        if orig is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = orig


# ── get_relay_names tests ────────────────────────────────────────────


class TestGetRelayNames(unittest.TestCase):
    """Test RELAYS env var parsing and validation."""

    def test_single_relay(self) -> None:
        with patch.dict(os.environ, {"RELAYS": "ibkr"}):
            self.assertEqual(get_relay_names(), ["ibkr"])

    def test_whitespace_trimmed(self) -> None:
        with patch.dict(os.environ, {"RELAYS": "  ibkr  "}):
            self.assertEqual(get_relay_names(), ["ibkr"])

    def test_case_normalized_to_lower(self) -> None:
        with patch.dict(os.environ, {"RELAYS": "IBKR"}):
            self.assertEqual(get_relay_names(), ["ibkr"])

    def test_empty_returns_empty(self) -> None:
        with patch.dict(os.environ, {"RELAYS": ""}):
            self.assertEqual(get_relay_names(), [])

    def test_unset_returns_empty(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RELAYS", None)
            self.assertEqual(get_relay_names(), [])

    def test_unknown_relay_raises(self) -> None:
        with patch.dict(os.environ, {"RELAYS": "unknown"}), \
             self.assertRaises(SystemExit) as ctx:
            get_relay_names()
        self.assertIn("unknown", str(ctx.exception))

    def test_skips_empty_segments(self) -> None:
        with patch.dict(os.environ, {"RELAYS": "ibkr,,"}):
            self.assertEqual(get_relay_names(), ["ibkr"])

    def test_only_commas_returns_empty(self) -> None:
        with patch.dict(os.environ, {"RELAYS": ",,,"}):
            self.assertEqual(get_relay_names(), [])


class TestValidRelayNames(unittest.TestCase):
    """Test that _VALID_RELAY_NAMES is derived from the Literal type."""

    def test_ibkr_is_valid(self) -> None:
        self.assertIn("ibkr", _VALID_RELAY_NAMES)


class TestAdapterContract(unittest.TestCase):
    """Verify every registered relay name has a valid adapter module.

    Catches missing ``build_relay`` at test time instead of runtime.
    """

    def test_all_adapters_export_build_relay(self) -> None:
        for name in sorted(_VALID_RELAY_NAMES):
            with self.subTest(relay=name):
                mod = importlib.import_module(f"relays.{name}")
                build_fn = getattr(mod, "build_relay", None)
                self.assertIsNotNone(
                    build_fn,
                    f"relays.{name} does not export build_relay()",
                )
                self.assertTrue(
                    callable(build_fn),
                    f"relays.{name}.build_relay is not callable",
                )


# ── _load_adapter tests ─────────────────────────────────────────────


class TestLoadAdapter(unittest.TestCase):
    """Test adapter loading via importlib."""

    def test_loads_ibkr_adapter(self) -> None:
        relay = _load_adapter("ibkr", notifiers=[])
        self.assertIsInstance(relay, BrokerRelay)
        self.assertEqual(relay.name, "ibkr")

    @patch("relay_core.registry.importlib.import_module", side_effect=ImportError("nope"))
    def test_import_error_raises_system_exit(self, _mock: MagicMock) -> None:
        with self.assertRaises(SystemExit) as ctx:
            _load_adapter("ibkr", notifiers=[])
        self.assertIn("Failed to import", str(ctx.exception))

    @patch("relay_core.registry.importlib.import_module")
    def test_missing_build_relay_raises(
        self, mock_import: MagicMock,
    ) -> None:
        mock_mod = MagicMock(spec=[])  # No build_relay attribute
        mock_import.return_value = mock_mod
        with self.assertRaises(SystemExit) as ctx:
            _load_adapter("ibkr", notifiers=[])
        self.assertIn("does not export build_relay", str(ctx.exception))


# ── load_relays integration test ─────────────────────────────────────


class TestLoadRelays(unittest.TestCase):
    """Test end-to-end relay loading."""

    @patch("relay_core.registry.load_notifiers", return_value=[])
    def test_loads_configured_relays(self, _mock: MagicMock) -> None:
        relays = load_relays()
        self.assertEqual(len(relays), 1)
        self.assertEqual(relays[0].name, "ibkr")

    @patch("relay_core.registry.load_notifiers", return_value=[])
    def test_relay_has_poller_configs(self, _mock: MagicMock) -> None:
        relays = load_relays()
        self.assertGreaterEqual(len(relays[0].poller_configs), 1)

    @patch("relay_core.registry.load_notifiers", return_value=[])
    def test_relay_has_listener_config(self, _mock: MagicMock) -> None:
        relays = load_relays()
        self.assertIsNotNone(relays[0].listener_config)

    @patch("relay_core.registry.load_notifiers", return_value=[])
    def test_env_relay_has_its_env_name_as_id_broker_and_name(self, _mock: MagicMock) -> None:
        """Existing dedup rows and watermarks are keyed on that name: the id must equal it."""
        relay = load_relays()[0]
        self.assertEqual((relay.id, relay.broker, relay.name), ("ibkr", "ibkr", "ibkr"))

    @patch("relay_core.registry.load_notifiers", return_value=[])
    def test_loads_notifiers_with_relay_prefix(self, mock_load: MagicMock) -> None:
        """load_relays passes the relay name as prefix to load_notifiers."""
        load_relays()
        mock_load.assert_called_once_with(prefix="IBKR_")


class TestFakeFillRelays(unittest.TestCase):
    """FAKE_FILL_RELAYS loads a relay without its broker adapter (development only)."""

    def _env(self, **values: str) -> "unittest.mock._patch_dict":
        return patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "local-dev", **values})

    def test_unset_means_none(self) -> None:
        with patch.dict(os.environ, {"FAKE_FILL_RELAYS": " "}):
            self.assertEqual(get_fake_fill_relay_names(["ibkr"]), [])

    def test_names_are_parsed_once_each(self) -> None:
        with self._env(FAKE_FILL_RELAYS="Kraken, ibkr,kraken,"):
            self.assertEqual(get_fake_fill_relay_names([]), ["kraken", "ibkr"])

    def test_unknown_name_fails_fast(self) -> None:
        with self._env(FAKE_FILL_RELAYS="binance"), \
             self.assertRaisesRegex(SystemExit, "Unknown relay 'binance' in FAKE_FILL_RELAYS"):
            get_fake_fill_relay_names([])

    def test_relay_cannot_be_real_and_fake(self) -> None:
        with self._env(FAKE_FILL_RELAYS="ibkr"), \
             self.assertRaisesRegex(SystemExit, "both RELAYS and FAKE_FILL_RELAYS"):
            get_fake_fill_relay_names(["ibkr"])

    def test_requires_the_debug_inbox_outside_the_local_stack(self) -> None:
        """Without it a made-up trade would be sent to the real destinations."""
        with patch.dict(os.environ, {"FAKE_FILL_RELAYS": "kraken"}):
            os.environ.pop("DEBUG_WEBHOOK_PATH", None)
            with self.assertRaisesRegex(SystemExit, "DEBUG_WEBHOOK_PATH is not"):
                get_fake_fill_relay_names([])
            with self.assertRaisesRegex(SystemExit, "DEBUG_WEBHOOK_PATH is not"):
                load_relays()

    @patch("relay_core.registry.load_notifiers", return_value=[])
    def test_local_stack_does_not_need_the_debug_inbox(self, _mock: MagicMock) -> None:
        with patch.dict(os.environ, {"RELAYS": "", "FAKE_FILL_RELAYS": "kraken"}):
            os.environ.pop("DEBUG_WEBHOOK_PATH", None)
            relays = load_relays(is_local_stack=True)
        self.assertEqual([relay.name for relay in relays], ["kraken"])

    @patch("relay_core.registry._load_adapter")
    @patch("relay_core.registry.load_notifiers", return_value=[])
    def test_relay_is_loaded_without_its_adapter(
        self, mock_notifiers: MagicMock, mock_adapter: MagicMock,
    ) -> None:
        with self._env(RELAYS="", FAKE_FILL_RELAYS="kraken"):
            relays = load_relays()
        mock_adapter.assert_not_called()
        self.assertEqual([relay.name for relay in relays], ["kraken"])
        self.assertEqual(relays[0].poller_configs, [])
        self.assertIsNone(relays[0].listener_config)
        mock_notifiers.assert_called_once_with(prefix="KRAKEN_")

    @patch("relay_core.registry.load_notifiers", return_value=[])
    def test_loaded_after_the_real_relays(self, _mock: MagicMock) -> None:
        with self._env(FAKE_FILL_RELAYS="kraken"):
            relays = load_relays()
        self.assertEqual([relay.name for relay in relays], ["ibkr", "kraken"])
        self.assertEqual([relay.is_fake_fill_only for relay in relays], [False, True])
        self.assertGreaterEqual(len(relays[0].poller_configs), 1)
        self.assertEqual(relays[1].poller_configs, [])


class TestLoadRelaysWithWebConsole(unittest.TestCase):
    """With WEB_CONSOLE_ENABLED on, notifiers come from the console db."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "console.sqlite")
        env = {
            "WEB_CONSOLE_ENABLED": "true",
            "CONSOLE_DB_PATH": self.db_path,
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": "https://example.com/from-env",
            "WEBHOOK_SECRET": "env-secret",
        }
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("DEBUG_WEBHOOK_PATH", None)

    @patch("relay_core.registry.load_notifiers")
    def test_first_boot_imports_env_notifiers_into_the_store(
        self, mock_env_loader: MagicMock,
    ) -> None:
        relays = load_relays(_ADMIN)
        # The env loader is bypassed entirely — the store is the source.
        mock_env_loader.assert_not_called()
        notifiers = relays[0].notifiers
        self.assertEqual(len(notifiers), 1)
        notifier = cast(WebhookNotifier, notifiers[0])
        self.assertEqual(notifier._url, "https://example.com/from-env")
        self.assertEqual(notifier.display_name, "Webhook")
        self.assertTrue(Path(self.db_path).exists())

    def test_store_wins_over_env_on_later_boots(self) -> None:
        load_relays(_ADMIN)
        with patch.dict(os.environ, {"TARGET_WEBHOOK_URL": "https://example.com/edited-env"}):
            relays = load_relays(_ADMIN)
        notifier = cast(WebhookNotifier, relays[0].notifiers[0])
        self.assertEqual(notifier._url, "https://example.com/from-env")

    def test_relays_record_deliveries_and_know_their_paused_notifiers(self) -> None:
        relay = load_relays(_ADMIN)[0]
        self.assertTrue(relay.records_deliveries)
        self.assertEqual(relay.paused_notifiers, [])

        notifier_id = relay.notifiers[0].instance_label
        with connect(self.db_path) as conn:
            conn.execute("UPDATE notifiers SET enabled = 0 WHERE id = ?", (notifier_id,))
            conn.commit()
        relay = load_relays(_ADMIN)[0]
        self.assertEqual(relay.notifiers, [])
        self.assertEqual(
            relay.paused_notifiers, [PausedNotifier(id=notifier_id, name="Webhook")],
        )

    def test_fake_fill_relay_gets_store_notifiers_and_records_deliveries(self) -> None:
        with patch.dict(os.environ, {
            "RELAYS": "", "FAKE_FILL_RELAYS": "kraken", "DEBUG_WEBHOOK_PATH": "local-dev",
        }):
            relay = load_relays(_ADMIN)[0]
        self.assertEqual(relay.name, "kraken")
        self.assertTrue(relay.records_deliveries)
        self.assertEqual(relay.owner_id, _ADMIN)
        # The env webhook was imported for the fake-fill relay too.
        self.assertEqual(len(relay.notifiers), 1)

    def test_every_relay_and_its_notifiers_belong_to_the_owner_of_the_env_relays(self) -> None:
        relays = load_relays(_ADMIN)
        self.assertEqual({relay.owner_id for relay in relays}, {_ADMIN})
        self.assertEqual(
            {notifier.owner_id for relay in relays for notifier in relay.notifiers}, {_ADMIN},
        )

    def test_notifiers_of_another_owner_in_the_store_are_not_loaded(self) -> None:
        """A relay defined in env is the admin's: it sends to the admin's notifiers only."""
        load_relays(_ADMIN)  # imports the env notifier for the admin
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO notifiers (id, owner_id, type, name, enabled, relays, settings,"
                " secrets, created_at, updated_at)"
                " SELECT 'theirs', ?, type, 'Theirs', 1, NULL, settings, secrets,"
                " created_at, updated_at FROM notifiers",
                (_OTHER_OWNER,),
            )
            conn.execute(
                "INSERT INTO notifiers (id, owner_id, type, name, enabled, relays, settings,"
                " secrets, created_at, updated_at)"
                " SELECT 'theirs-off', ?, type, 'Theirs, off', 0, NULL, settings, secrets,"
                " created_at, updated_at FROM notifiers WHERE id != 'theirs'",
                (_OTHER_OWNER,),
            )
            conn.commit()
        relay = load_relays(_ADMIN)[0]
        self.assertEqual([notifier.display_name for notifier in relay.notifiers], ["Webhook"])
        self.assertEqual(relay.paused_notifiers, [])

    def test_book_trade_keys_are_hashed_only_with_the_web_console_on(self) -> None:
        fill = Fill(
            source="flex", symbol="AAPL", assetClass="option", side=BuySell.BUY,
            volume=1.0, price=0.0, cost=0.0, fee=0.0,
            execId="TX1", orderId="ORD1", timestamp="2025-04-03T10:00:00", raw={},
        )
        with patch("relays.ibkr._book_trade_key", return_value="UXXXXXXX:AAPL"):
            hashing = load_relays(_ADMIN)[0].book_trade_key
            with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "false"}):
                readable = load_relays()[0].book_trade_key
            self.assertIsNotNone(hashing)
            self.assertIsNotNone(readable)
            if hashing is not None and readable is not None:
                self.assertEqual(readable(fill), "UXXXXXXX:AAPL")
                self.assertEqual(
                    hashing(fill), hash_book_trade_key(RelayId("ibkr"), "UXXXXXXX:AAPL", TEST_KEY),
                )

    def test_web_console_on_without_an_owner_is_refused(self) -> None:
        """Or the relays would run on env notifiers while the console edits the store."""
        with self.assertRaises(RuntimeError):
            load_relays()

    def test_an_owner_with_the_web_console_off_is_refused(self) -> None:
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "false"}), \
             self.assertRaises(RuntimeError):
            load_relays(_ADMIN)

    def test_flag_off_never_touches_the_store(self) -> None:
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "false"}):
            relays = load_relays()
        self.assertFalse(relays[0].records_deliveries)
        self.assertIsNone(relays[0].owner_id)
        self.assertEqual(len(relays[0].notifiers), 1)
        self.assertEqual(relays[0].notifiers[0].display_name, "")
        self.assertIsNone(relays[0].notifiers[0].owner_id)
        self.assertFalse(Path(self.db_path).exists())
