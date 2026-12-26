"""Unit tests for relay_core.main — poll loop outage reporting, startup."""

import asyncio
import hashlib
import os
import sqlite3
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

from relay_core import BrokerRelay, FetchConfigError, FetchError, PollerConfig
from relay_core.console.auth.sessions import check_session, sign_in
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.migration import copy_legacy_console_db
from relay_core.console_db.notifiers import OwnedNotifiers
from relay_core.console_db.users import get_admin, owner_id_of_user
from relay_core.deliveries.recorder import RetryNotQueuedError, open_delivery_recorder
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.health import OutageAlert
from relay_core.main import NEEDS_ACTION_PAUSE_S, _poll_loop, amain, prepare_console_dbs
from relay_core.notifier import NotificationError
from relay_core.notifier.env_import import load_records_at_startup
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

_IBKR = RelayId("ibkr")

# The admin, as ``prepare_console_dbs`` returns it.
_ADMIN = OwnerId("a" * 32)


def _relay(pollers: int = 1, interval: int = 600) -> BrokerRelay:
    configs = [
        PollerConfig(fetch=lambda: "<xml/>", parse=lambda _raw: ([], []), interval=interval)
        for _ in range(pollers)
    ]
    relay = BrokerRelay(
        id=_IBKR, broker="ibkr", name="ibkr",
        notifiers=[], poller_configs=configs, outage_alert_after_s=900,
    )
    relay.poll_locks = [asyncio.Lock() for _ in configs]
    return relay


_ALERT = OutageAlert(subject="s", body="b", key="outage:ibkr:poller")


@patch("relay_core.main.send_alert")
@patch("relay_core.main.OutageTracker")
@patch("relay_core.main.poll_once")
class TestPollLoopOutageReporting(unittest.IsolatedAsyncioTestCase):
    """Each cycle's outcome reaches the tracker; its alerts reach send_alert.

    poll_once's last side effect is CancelledError, which ends the loop.
    asyncio.sleep is mocked, so self.mock_sleep records each delay chosen.
    """

    def setUp(self) -> None:
        patcher = patch("relay_core.main.asyncio.sleep", new_callable=AsyncMock)
        self.mock_sleep = patcher.start()
        self.addCleanup(patcher.stop)

    async def _run(
        self, mock_poll: MagicMock, *outcomes: object, relay: BrokerRelay | None = None,
    ) -> None:
        mock_poll.side_effect = [*outcomes, asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await _poll_loop(relay or _relay(), 0)

    async def test_fetch_error_records_failure_with_reason(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_failure.return_value = None
        await self._run(mock_poll, FetchError("Flex SendRequest failed: [1018] Too many requests"))
        mock_tracker_cls.assert_called_once_with("ibkr", "poller", 900)
        tracker.record_failure.assert_called_once_with(
            "Flex SendRequest failed: [1018] Too many requests",
            needs_action=False, retry_in_s=None,
        )
        mock_send.assert_not_called()
        # A transient failure keeps the normal interval.
        self.assertEqual(self.mock_sleep.call_args_list, [call(600)])

    async def test_fetch_config_error_needs_action(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_failure.return_value = _ALERT
        await self._run(
            mock_poll, FetchConfigError("Flex SendRequest failed: [1015] Token is invalid."),
        )
        tracker.record_failure.assert_called_once_with(
            "Flex SendRequest failed: [1015] Token is invalid.",
            needs_action=True, retry_in_s=NEEDS_ACTION_PAUSE_S,
        )
        mock_send.assert_called_once_with(subject="s", body="b", key="outage:ibkr:poller")
        self.assertEqual(self.mock_sleep.call_args_list, [call(NEEDS_ACTION_PAUSE_S)])

    async def test_needs_action_pause_is_two_hours(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        self.assertEqual(NEEDS_ACTION_PAUSE_S, 2 * 3600)

    async def test_pause_never_shortens_a_longer_interval(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        mock_tracker_cls.return_value.record_failure.return_value = None
        await self._run(
            mock_poll, FetchConfigError("[1012] Token has expired."),
            relay=_relay(interval=4 * 3600),
        )
        self.assertEqual(self.mock_sleep.call_args_list, [call(4 * 3600)])

    async def test_poll_after_pause_returns_to_normal_interval(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_failure.return_value = None
        tracker.record_success.return_value = None
        await self._run(mock_poll, FetchConfigError("[1012] Token has expired."), [])
        self.assertEqual(
            self.mock_sleep.call_args_list, [call(NEEDS_ACTION_PAUSE_S), call(600)],
        )

    async def test_success_records_success(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_success.return_value = None
        await self._run(mock_poll, [])
        tracker.record_success.assert_called_once_with()
        tracker.record_failure.assert_not_called()

    async def test_notification_error_counts_as_fetch_success(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        """Delivery failures alert from the notifier — not a broker outage."""
        tracker = mock_tracker_cls.return_value
        tracker.record_success.return_value = None
        await self._run(mock_poll, NotificationError([("WebhookNotifier", RuntimeError("503"))]))
        tracker.record_success.assert_called_once_with()
        tracker.record_failure.assert_not_called()

    async def test_unqueued_delivery_retry_is_not_a_broker_outage(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        """The fetch worked; only the deliveries db write failed."""
        tracker = mock_tracker_cls.return_value
        tracker.record_success.return_value = None
        await self._run(mock_poll, RetryNotQueuedError("cannot queue the retry"))
        tracker.record_success.assert_called_once_with()
        tracker.record_failure.assert_not_called()

    async def test_unexpected_error_reports_type_only(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_failure.return_value = None
        await self._run(mock_poll, KeyError("https://example.com/?t=secret"))
        reason = tracker.record_failure.call_args.args[0]
        self.assertEqual(reason, "Poll cycle crashed with KeyError — see relay logs")
        self.assertNotIn("secret", reason)

    async def test_tracker_alert_is_sent(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_failure.return_value = _ALERT
        await self._run(mock_poll, FetchError("down"))
        mock_send.assert_called_once_with(subject="s", body="b", key="outage:ibkr:poller")

    async def test_multi_poller_relay_names_each_poller(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        mock_poll.side_effect = [asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await _poll_loop(_relay(pollers=2), 1)
        self.assertEqual(mock_tracker_cls.call_args, call("ibkr", "poller 2", 900))


@dataclass(frozen=True, slots=True)
class _StartupMocks:
    prepare_console_dbs: MagicMock
    load_relays: MagicMock
    validate_delivery_settings: MagicMock
    delivery_retry_worker: AsyncMock


async def _start_amain(test: unittest.TestCase, web_console_enabled: str) -> _StartupMocks:
    """Run amain() until it waits forever, then stop it."""
    with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": web_console_enabled}), \
         patch("relay_core.main.configure_logging"), \
         patch("relay_core.main.prepare_console_dbs", return_value=_ADMIN) as prepare, \
         patch("relay_core.main.load_relays", return_value=[]) as load_relays, \
         patch("relay_core.main.init_relays"), \
         patch("relay_core.main.start_api_server", new_callable=AsyncMock), \
         patch("relay_core.main.validate_delivery_settings") as validate, \
         patch("relay_core.main.run_delivery_retries", new_callable=AsyncMock) as worker:
        task = asyncio.get_running_loop().create_task(amain())
        # Everything amain awaits before its final wait is mocked, so a
        # few loop turns reach that wait and run the tasks it started.
        for _ in range(3):
            await asyncio.sleep(0)
        test.assertFalse(task.done())
        task.cancel()
        with test.assertRaises(asyncio.CancelledError):
            await task
    return _StartupMocks(prepare, load_relays, validate, worker)


class TestDeliveryRetryWorkerStartup(unittest.IsolatedAsyncioTestCase):
    """The delivery retry worker runs only with the web console on.

    With the flag off nothing of the deliveries db may run: the worker would
    create deliveries.db, and a bad delivery setting would stop a relay that
    does not use it.
    """

    async def test_worker_starts_with_the_web_console_on(self) -> None:
        mocks = await _start_amain(self, "true")
        mocks.validate_delivery_settings.assert_called_once_with()
        mocks.delivery_retry_worker.assert_awaited_once_with()

    async def test_worker_does_not_start_with_the_web_console_off(self) -> None:
        mocks = await _start_amain(self, "false")
        mocks.validate_delivery_settings.assert_not_called()
        mocks.delivery_retry_worker.assert_not_called()


class TestConsoleDbsArePreparedAtStartup(unittest.IsolatedAsyncioTestCase):
    """The console's databases are prepared first — only with the web console on.

    With the flag off there are no users and nothing is owned: preparing
    would create the console db and require a CONSOLE_PASSWORD a headless
    deployment does not have.
    """

    async def test_relays_load_for_the_admin_with_the_web_console_on(self) -> None:
        with patch("relay_core.main.time.time", return_value=1234.9):
            mocks = await _start_amain(self, "true")
        mocks.prepare_console_dbs.assert_called_once_with(now=1234)
        # The admin owns every relay defined in env.
        mocks.load_relays.assert_called_once_with(_ADMIN)

    async def test_preparing_comes_first(self) -> None:
        """A failure must stop the start before anything else reads the console db."""
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "true"}), \
             patch("relay_core.main.configure_logging"), \
             patch(
                 "relay_core.main.prepare_console_dbs",
                 side_effect=SystemExit("CONSOLE_PASSWORD is required"),
             ), \
             patch("relay_core.main.load_relays") as load_relays, \
             self.assertRaises(SystemExit):
            await amain()
        load_relays.assert_not_called()

    async def test_nothing_is_prepared_and_nobody_owns_the_relays_with_the_web_console_off(
        self,
    ) -> None:
        mocks = await _start_amain(self, "false")
        mocks.prepare_console_dbs.assert_not_called()
        mocks.load_relays.assert_called_once_with(None)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestPrepareConsoleDbs(unittest.TestCase):
    """The start of a deployment with the web console on, on real files."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "config"
        self.console_db_path = self.dir / "console.sqlite"
        self.deliveries_db_path = self.dir / "deliveries.sqlite"
        patcher = patch.dict(os.environ, {
            "WEB_CONSOLE_ENABLED": "true",
            "CONSOLE_PASSWORD": "correct-horse-battery",
            "CONSOLE_DB_PATH": str(self.console_db_path),
            "DELIVERIES_DB_PATH": str(self.deliveries_db_path),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONSOLE_USER", None)

    def _create_legacy_files(self) -> None:
        """What a deployment from before users and owners left on its volume."""
        self.dir.mkdir(parents=True)
        console = sqlite3.connect(str(self.dir / "console.db"))
        console.execute("CREATE TABLE console_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        console.execute(
            "INSERT INTO console_meta VALUES ('notifiers_seeded_at', '2026-01-01T00:00:00Z')",
        )
        console.execute(
            "CREATE TABLE notifiers (id TEXT PRIMARY KEY, type TEXT NOT NULL,"
            " name TEXT NOT NULL, enabled INTEGER NOT NULL, relays TEXT,"
            " settings TEXT NOT NULL, secrets TEXT NOT NULL, created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL)"
        )
        console.execute(
            "INSERT INTO notifiers VALUES ('n1', 'webhook', 'Prod hook', 1, '[\"ibkr\"]',"
            " '{\"url\":\"https://example.com/hook\"}',"
            " '{\"secret\":\"0123456789abcdef-signing-key\"}',"
            " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        console.execute(
            "CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, password_fp TEXT NOT NULL,"
            " created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)"
        )
        console.execute("INSERT INTO sessions VALUES ('old-hash', 'old-fp', 0, 9999999999)")
        console.commit()
        console.close()

        deliveries = sqlite3.connect(str(self.dir / "deliveries.db"))
        deliveries.execute(
            "CREATE TABLE deliveries (delivery_id TEXT NOT NULL, notifier_id TEXT NOT NULL,"
            " notifier_name TEXT NOT NULL, relay TEXT NOT NULL, state TEXT NOT NULL,"
            " attempts INTEGER NOT NULL, retry_count INTEGER NOT NULL,"
            " is_resent_by_engine INTEGER NOT NULL, has_debug_override INTEGER NOT NULL,"
            " last_error TEXT, payload TEXT, created_at INTEGER NOT NULL,"
            " updated_at INTEGER NOT NULL, next_attempt_at INTEGER,"
            " PRIMARY KEY (delivery_id, notifier_id))"
        )
        deliveries.execute(
            "INSERT INTO deliveries VALUES ('d1', 'n1', 'Prod hook', 'ibkr', 'delivered',"
            " 1, 0, 0, 0, NULL, NULL, 1800000000, 1800000000, NULL)"
        )
        deliveries.commit()
        deliveries.close()

    def _notifier_ids_of(self, owner_id: OwnerId) -> list[str]:
        with connect_console_db() as conn:
            return [row.id for row in OwnedNotifiers(conn, owner_id).list_notifiers()]

    def test_new_deployment_gets_both_files_and_the_admin(self) -> None:
        admin = prepare_console_dbs(now=100)
        self.assertEqual(
            sorted(path.name for path in self.dir.iterdir()),
            ["console.sqlite", "deliveries.sqlite"],
        )
        with connect_console_db() as conn:
            stored_admin = get_admin(conn)
        self.assertIsNotNone(stored_admin)
        if stored_admin is not None:
            self.assertEqual(owner_id_of_user(stored_admin.id), admin)

    def test_earlier_files_open_with_everything_owned_by_the_admin(self) -> None:
        self._create_legacy_files()
        admin = prepare_console_dbs(now=100)

        self.assertEqual(self._notifier_ids_of(admin), ["n1"])
        with connect_deliveries_db() as conn:
            rows = conn.execute(
                "SELECT owner_id, relay_id, delivery_id, notifier_id, state FROM deliveries",
            ).fetchall()
        self.assertEqual(rows, [(admin, "ibkr", "d1", "n1", "delivered")])

    def test_a_delivery_made_before_is_not_sent_again(self) -> None:
        """The engine re-sends unmarked fills; the notifier that has them is skipped."""
        self._create_legacy_files()
        admin = prepare_console_dbs(now=100)
        with open_delivery_recorder(
            owner_id=admin, relay_id=_IBKR, delivery_id="d1",
        ) as recorder:
            self.assertEqual(recorder.find_delivered_or_queued_notifier_ids(), {"n1"})

    def test_the_admin_signs_in_and_sessions_of_a_shared_password_are_gone(self) -> None:
        self._create_legacy_files()
        prepare_console_dbs(now=100)
        self.assertIsNone(check_session("old-hash", now=100))
        self.assertIsNotNone(sign_in("admin", "correct-horse-battery", ttl_s=60, now=100))

    def test_env_notifiers_are_not_imported_a_second_time(self) -> None:
        """The import marker travels with the copied file."""
        self._create_legacy_files()
        env = {
            "NOTIFIERS": "webhook", "TARGET_WEBHOOK_URL": "https://example.com/from-env",
            "WEBHOOK_SECRET": "0123456789abcdef-signing-key",
        }
        admin = prepare_console_dbs(now=100)
        with patch.dict(os.environ, env), self.assertLogs("notifier.env_import", level="WARNING"):
            records = load_records_at_startup(["ibkr"], admin)
        self.assertEqual([record.id for record in records], ["n1"])

    def test_earlier_files_are_left_byte_for_byte(self) -> None:
        self._create_legacy_files()
        before = (_sha256(self.dir / "console.db"), _sha256(self.dir / "deliveries.db"))
        prepare_console_dbs(now=100)
        after = (_sha256(self.dir / "console.db"), _sha256(self.dir / "deliveries.db"))
        self.assertEqual(after, before)

    def test_no_other_file_is_made(self) -> None:
        """Nothing here touches the dedup or metadata db, so no trade is sent again."""
        self._create_legacy_files()
        prepare_console_dbs(now=100)
        with connect_console_db(), connect_deliveries_db():
            pass
        self.assertEqual(
            {path.name for path in self.dir.iterdir()} - {
                # The write-ahead files of the two connections just opened.
                "console.sqlite-wal", "console.sqlite-shm",
                "deliveries.sqlite-wal", "deliveries.sqlite-shm",
            },
            {"console.db", "deliveries.db", "console.sqlite", "deliveries.sqlite"},
        )

    def test_later_starts_change_nothing(self) -> None:
        self._create_legacy_files()
        admin = prepare_console_dbs(now=100)
        self.assertEqual(prepare_console_dbs(now=200), admin)
        self.assertEqual(self._notifier_ids_of(admin), ["n1"])
        with connect_deliveries_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 1)

    def test_a_start_interrupted_after_the_copy_is_finished_by_the_next(self) -> None:
        """The copy was published, but the process stopped before the admin
        existed: the notifiers still wait for their owner."""
        self._create_legacy_files()
        self.assertTrue(copy_legacy_console_db())
        admin = prepare_console_dbs(now=100)
        self.assertEqual(self._notifier_ids_of(admin), ["n1"])

    def test_a_start_interrupted_before_the_deliveries_db_is_finished_by_the_next(self) -> None:
        self._create_legacy_files()
        with patch(
            "relay_core.main.migrate_legacy_deliveries_db",
            side_effect=sqlite3.OperationalError("disk I/O error"),
        ), self.assertRaises(SystemExit):
            prepare_console_dbs(now=100)
        self.assertFalse(self.deliveries_db_path.exists())

        admin = prepare_console_dbs(now=200)
        self.assertEqual(self._notifier_ids_of(admin), ["n1"])
        with connect_deliveries_db() as conn:
            owners = conn.execute("SELECT owner_id FROM deliveries").fetchall()
        self.assertEqual(owners, [(admin,)])

    def test_file_of_another_schema_version_stops_the_start(self) -> None:
        prepare_console_dbs(now=100)
        with connect_deliveries_db() as conn:
            conn.execute("PRAGMA user_version = 99")
            conn.commit()
        with self.assertRaises(SystemExit) as ctx:
            prepare_console_dbs(now=200)
        self.assertIn("The deliveries db has schema version 99", str(ctx.exception))
        self.assertNotIn(str(self.dir), str(ctx.exception))

    def test_path_that_names_an_unversioned_file_stops_the_start_and_says_what_to_do(self) -> None:
        self._create_legacy_files()
        with patch.dict(os.environ, {"CONSOLE_DB_PATH": str(self.dir / "console.db")}), \
             self.assertRaises(SystemExit) as ctx:
            prepare_console_dbs(now=100)
        self.assertIn("no schema version", str(ctx.exception))
        self.assertIn("CONSOLE_DB_PATH", str(ctx.exception))

    def test_following_that_message_copies_older_files_with_custom_names(self) -> None:
        self._create_legacy_files()
        (self.dir / "console.db").rename(self.dir / "my-console.db")
        (self.dir / "deliveries.db").rename(self.dir / "my-deliveries.db")
        with patch.dict(os.environ, {
            "CONSOLE_DB_PATH": str(self.dir / "my-console.db"),
            "DELIVERIES_DB_PATH": str(self.dir / "my-deliveries.db"),
        }), self.assertRaises(SystemExit) as ctx:
            prepare_console_dbs(now=100)
        message = str(ctx.exception)
        self.assertIn("a new file name in the same directory", message)
        self.assertIn("name the older file console.db (console db)", message)
        self.assertIn("or deliveries.db (deliveries db)", message)
        self.assertIn("plus -wal", message)

        # What the message says to do; setUp already sets the new names.
        (self.dir / "my-console.db").rename(self.dir / "console.db")
        (self.dir / "my-deliveries.db").rename(self.dir / "deliveries.db")
        admin = prepare_console_dbs(now=200)
        self.assertEqual(self._notifier_ids_of(admin), ["n1"])
        with connect_deliveries_db() as conn:
            rows = conn.execute("SELECT owner_id, delivery_id FROM deliveries").fetchall()
        self.assertEqual(rows, [(admin, "d1")])

    def test_file_that_cannot_be_written_stops_the_start_without_naming_its_path(self) -> None:
        self.dir.mkdir(parents=True)
        blocker = self.dir / "not-a-directory"
        blocker.write_text("")
        with patch.dict(os.environ, {"DELIVERIES_DB_PATH": str(blocker / "deliveries.sqlite")}), \
             self.assertRaises(SystemExit) as ctx:
            prepare_console_dbs(now=100)
        self.assertIn("DELIVERIES_DB_PATH", str(ctx.exception))
        self.assertNotIn(str(blocker), str(ctx.exception))
