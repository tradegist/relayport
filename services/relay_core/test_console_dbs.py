"""Unit tests for the start of the web console's databases, on real files."""

import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relay_core.console.auth.sessions import check_session, sign_in
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.migration import copy_legacy_console_db
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers
from relay_core.console_db.users import get_admin, owner_id_of_user
from relay_core.console_dbs import prepare_console_dbs
from relay_core.dedup import get_processed_ids, init_db, mark_book_trade_keys, mark_processed_batch
from relay_core.dedup.hashed_book_trade_keys import hash_book_trade_key
from relay_core.deliveries.recorder import open_delivery_recorder
from relay_core.deliveries.store import DeliveryKey, OwnedDeliveries
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.encryption import loaded_key
from relay_core.encryption.key_file import KEY_FILE_NAME, PREVIOUS_KEY_FILE_NAME
from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.test_support import (
    OTHER_KEY,
    OTHER_SECRET,
    TEST_KEY,
    TEST_SECRET,
    write_key_file,
)
from relay_core.notifier.env_import import load_records_at_startup
from relay_core.owner_id import OwnerId
from relay_core.previous_key_check import UNUSED, USED, check_previous_key
from relay_core.relay_id import RelayId
from relay_core.versioned_db import DeletedContentError

_IBKR = RelayId("ibkr")
_DELIVERY = DeliveryKey(relay_id=_IBKR, delivery_id="d2", notifier_id="n1")

_SECRET = "0123456789abcdef-signing-key"
_ACCOUNT = "UXXXXXXX"
_BOOK_TRADE_KEY = f"{_ACCOUNT}:AAPL:BUY:100"


class _StartTestCase(unittest.TestCase):
    """A deployment's directories, with a key file."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "config"
        self.dedup_db_path = Path(tmp.name) / "dedup" / "fills.db"
        self.key_path = Path(tmp.name) / "secrets" / KEY_FILE_NAME
        self.previous_key_path = self.key_path.with_name(PREVIOUS_KEY_FILE_NAME)
        write_key_file(self.key_path)
        self.console_db_path = self.dir / "console.sqlite"
        self.deliveries_db_path = self.dir / "deliveries.sqlite"
        patcher = patch.dict(os.environ, {
            "WEB_CONSOLE_ENABLED": "true",
            "CONSOLE_PASSWORD": "correct-horse-battery",
            "CONSOLE_DB_PATH": str(self.console_db_path),
            "DELIVERIES_DB_PATH": str(self.deliveries_db_path),
            "ENCRYPTION_KEY_PATH": str(self.key_path),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CONSOLE_USER", None)
        dedup_patcher = patch("relay_core.dedup.DEDUP_DB_PATH", str(self.dedup_db_path))
        dedup_patcher.start()
        self.addCleanup(dedup_patcher.stop)
        alert_patcher = patch("relay_core.deliveries.retries.send_alert")
        self.mock_alert = alert_patcher.start()
        self.addCleanup(alert_patcher.stop)
        # The start loads the key itself, from the file.
        loaded_key._reset()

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
            " 1, 0, 0, 0, NULL, NULL, 1800000000, 1800000000, NULL),"
            " ('d2', 'n1', 'Prod hook', 'ibkr', 'retrying', 1, 0, 0, 0, 'HTTP 503',"
            f" '{{\"account\":\"{_ACCOUNT}\"}}', 1800000000, 1800000000, 1800000060)"
        )
        deliveries.commit()
        deliveries.close()

    def _notifier_ids_of(self, owner_id: OwnerId) -> list[str]:
        with connect_console_db() as conn:
            return [row.id for row in OwnedNotifiers(conn, owner_id).list_notifiers()]

    def _retry_payload(self, owner_id: OwnerId) -> str | None:
        with connect_deliveries_db() as conn:
            return OwnedDeliveries(conn, owner_id).get_retry_payload(_DELIVERY)

    def _file_names(self) -> list[str]:
        return sorted(path.name for path in self.dir.iterdir())

    def _assert_nothing_is_readable(self) -> None:
        """No file of the deployment holds a secret, a URL or an account id."""
        for directory in (self.dir, self.dedup_db_path.parent):
            for path in directory.iterdir() if directory.exists() else ():
                content = path.read_bytes()
                for value in (_SECRET, "example.com", _ACCOUNT):
                    self.assertNotIn(value.encode(), content, path.name)

    def _snapshot(self) -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in self.dir.iterdir()}


class TestPrepareConsoleDbs(_StartTestCase):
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
        self.assertEqual(rows, [
            (admin, "ibkr", "d1", "n1", "delivered"), (admin, "ibkr", "d2", "n1", "retrying"),
        ])
        self.assertEqual(self._retry_payload(admin), f'{{"account":"{_ACCOUNT}"}}')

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

    def test_earlier_files_are_deleted_and_nothing_readable_is_left(self) -> None:
        self._create_legacy_files()
        for name in ("console.db-wal", "deliveries.db-shm"):
            (self.dir / name).touch()
        prepare_console_dbs(now=100)
        self.assertEqual(self._file_names(), ["console.sqlite", "deliveries.sqlite"])
        self._assert_nothing_is_readable()

    def test_an_earlier_file_added_later_is_reported_and_never_deleted(self) -> None:
        """It was not copied, so it may be the only copy of what it holds."""
        self._create_legacy_files()
        prepare_console_dbs(now=100)
        self.dir.rename(self.dir.with_name("current"))
        self._create_legacy_files()
        for name in ("console.sqlite", "deliveries.sqlite"):
            shutil.copy(self.dir.with_name("current") / name, self.dir / name)
        with self.assertLogs("relays", level="WARNING") as logs:
            prepare_console_dbs(now=200)
        self.assertIn("console.db, a file of an earlier version", logs.output[0])
        self.assertIn("deliveries.db, a file of an earlier version", logs.output[1])
        self.assertTrue((self.dir / "console.db").exists())
        self.assertTrue((self.dir / "deliveries.db").exists())

    def test_earlier_files_are_kept_when_a_copied_value_cannot_be_read_back(self) -> None:
        self._create_legacy_files()
        with patch(
            "relay_core.console_dbs.encrypt_payloads_of_all_owners",
            side_effect=sqlite3.OperationalError("disk I/O error"),
        ), self.assertRaises(SystemExit):
            prepare_console_dbs(now=100)
        self.assertTrue((self.dir / "console.db").exists())
        self.assertTrue((self.dir / "deliveries.db").exists())
        # The next start finishes, and only then deletes them.
        prepare_console_dbs(now=200)
        self.assertEqual(self._file_names(), ["console.sqlite", "deliveries.sqlite"])

    def test_side_file_left_by_an_interrupted_deletion_is_deleted(self) -> None:
        self._create_legacy_files()
        (self.dir / "console.db-wal").write_text(_SECRET)
        real_unlink = Path.unlink

        def unlink(path: Path, missing_ok: bool = False) -> None:
            if path.name == "console.db-wal":
                raise OSError("interrupted")
            real_unlink(path, missing_ok=missing_ok)

        # The bytes above are no write-ahead log, so SQLite ignores them.
        with patch.object(Path, "unlink", unlink), self.assertRaises(SystemExit):
            prepare_console_dbs(now=100)
        self.assertFalse((self.dir / "console.db").exists())
        prepare_console_dbs(now=200)
        self.assertEqual(self._file_names(), ["console.sqlite", "deliveries.sqlite"])

    def test_console_db_with_the_name_of_the_earlier_file_is_not_deleted(self) -> None:
        with patch.dict(os.environ, {"CONSOLE_DB_PATH": str(self.dir / "console.db")}), \
             self.assertNoLogs("relays", level="WARNING"):
            admin = prepare_console_dbs(now=100)
            self.assertEqual(prepare_console_dbs(now=200), admin)
        self.assertTrue((self.dir / "console.db").exists())

    def test_later_starts_change_nothing(self) -> None:
        self._create_legacy_files()
        admin = prepare_console_dbs(now=100)
        self.assertEqual(prepare_console_dbs(now=200), admin)
        self.assertEqual(self._notifier_ids_of(admin), ["n1"])
        with connect_deliveries_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 2)

    def test_a_start_interrupted_after_the_copy_is_finished_by_the_next(self) -> None:
        """The copy was published, but the process stopped before the admin
        existed: the notifiers still wait for their owner."""
        self._create_legacy_files()
        self.assertTrue(copy_legacy_console_db(EncryptionKeys(TEST_KEY)))
        admin = prepare_console_dbs(now=100)
        self.assertEqual(self._notifier_ids_of(admin), ["n1"])

    def test_a_start_interrupted_before_the_deliveries_db_is_finished_by_the_next(self) -> None:
        self._create_legacy_files()
        with patch(
            "relay_core.console_dbs.migrate_legacy_deliveries_db",
            side_effect=sqlite3.OperationalError("disk I/O error"),
        ), self.assertRaises(SystemExit):
            prepare_console_dbs(now=100)
        self.assertFalse(self.deliveries_db_path.exists())

        admin = prepare_console_dbs(now=200)
        self.assertEqual(self._notifier_ids_of(admin), ["n1"])
        with connect_deliveries_db() as conn:
            owners = conn.execute("SELECT owner_id FROM deliveries").fetchall()
        self.assertEqual(owners, [(admin,), (admin,)])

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
        self.assertEqual(rows, [(admin, "d1"), (admin, "d2")])

    def test_file_that_cannot_be_written_stops_the_start_without_naming_its_path(self) -> None:
        self.dir.mkdir(parents=True)
        blocker = self.dir / "not-a-directory"
        blocker.write_text("")
        with patch.dict(os.environ, {"DELIVERIES_DB_PATH": str(blocker / "deliveries.sqlite")}), \
             self.assertRaises(SystemExit) as ctx:
            prepare_console_dbs(now=100)
        self.assertIn("DELIVERIES_DB_PATH", str(ctx.exception))
        self.assertNotIn(str(blocker), str(ctx.exception))


class _FilledTestCase(_StartTestCase):
    """A deployment that already ran, with one notifier and one queued retry."""

    def setUp(self) -> None:
        super().setUp()
        self.admin = prepare_console_dbs(now=100)
        with connect_console_db() as conn:
            OwnedNotifiers(conn, self.admin).insert_notifier(NotifierRow(
                id="n1", owner_id=self.admin, type="webhook", name="Prod hook", enabled=True,
                relays=None, settings_json='{"url":"https://example.com/hook"}',
                secrets_json=f'{{"secret":"{_SECRET}"}}',
                created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            ))
        with connect_deliveries_db() as conn:
            OwnedDeliveries(conn, self.admin).record_send_outcome(
                _DELIVERY, notifier_name="Prod hook", state="retrying", attempts=1,
                error="HTTP 503", now=100, payload_json=f'{{"account":"{_ACCOUNT}"}}',
                next_attempt_at=160,
            )
        loaded_key._reset()

    def _change_key(self) -> None:
        write_key_file(self.key_path, OTHER_SECRET)
        write_key_file(self.previous_key_path, TEST_SECRET)

    def _assert_everything_reads(self) -> None:
        self.assertEqual(self._notifier_ids_of(self.admin), ["n1"])
        self.assertEqual(self._retry_payload(self.admin), f'{{"account":"{_ACCOUNT}"}}')

    def _assert_nothing_names(self, key_id: str) -> None:
        for path in self.dir.iterdir():
            self.assertNotIn(key_id.encode(), path.read_bytes(), path.name)


class TestWrongKey(_FilledTestCase):
    def test_missing_key_stops_the_start_and_changes_nothing(self) -> None:
        self.key_path.unlink()
        before = self._snapshot()
        with self.assertRaisesRegex(SystemExit, "encryption key is missing"):
            prepare_console_dbs(now=200)
        self.assertEqual(self._snapshot(), before)

    def test_another_key_stops_the_start_and_changes_nothing(self) -> None:
        write_key_file(self.key_path, OTHER_SECRET)
        before = self._snapshot()
        with self.assertRaisesRegex(SystemExit, "encrypted with another key") as ctx:
            prepare_console_dbs(now=200)
        self.assertEqual(
            {name: self._snapshot()[name] for name in before if name.endswith(".sqlite")},
            {name: content for name, content in before.items() if name.endswith(".sqlite")},
        )
        self.assertNotIn(str(self.dir), str(ctx.exception))
        write_key_file(self.key_path)
        prepare_console_dbs(now=300)
        self._assert_everything_reads()

    def test_another_key_is_refused_when_only_one_file_names_the_old_one(self) -> None:
        write_key_file(self.key_path, OTHER_SECRET)
        for kept in (self.console_db_path, self.deliveries_db_path):
            with self.subTest(kept=kept.name):
                other = (
                    self.deliveries_db_path if kept == self.console_db_path
                    else self.console_db_path
                )
                moved = other.with_suffix(".moved")
                other.rename(moved)
                with self.assertRaisesRegex(SystemExit, "encrypted with another key"):
                    prepare_console_dbs(now=200)
                self.assertFalse(other.exists())
                moved.rename(other)

    def test_another_key_is_refused_with_nothing_stored(self) -> None:
        """The console db names its key, so secrets stored later match earlier ones."""
        with connect_console_db() as conn:
            conn.execute("DELETE FROM notifiers")
            conn.commit()
        self.deliveries_db_path.unlink()
        write_key_file(self.key_path, OTHER_SECRET)
        with self.assertRaisesRegex(SystemExit, "encrypted with another key"):
            prepare_console_dbs(now=200)


    def test_notifier_of_another_key_is_refused_whatever_the_marker_says(self) -> None:
        with connect_console_db() as conn:
            conn.execute("UPDATE console_meta SET value = ? WHERE key = ?", (
                OTHER_KEY.key_id, "encryption_key_id",
            ))
            conn.commit()
        self.deliveries_db_path.unlink()
        write_key_file(self.key_path, OTHER_SECRET)
        with self.assertRaisesRegex(SystemExit, "encrypted with another key"):
            prepare_console_dbs(now=200)


class TestDamagedValues(_FilledTestCase):
    def test_damaged_notifier_stops_the_start_and_is_named(self) -> None:
        with connect_console_db() as conn:
            conn.execute("UPDATE notifiers SET settings = secrets")
            conn.commit()
        with self.assertRaisesRegex(SystemExit, "Notifier n1: stored settings") as ctx:
            prepare_console_dbs(now=200)
        self.assertNotIn(_SECRET, str(ctx.exception))

    def test_damaged_retry_is_ended_with_an_alert_and_the_start_goes_on(self) -> None:
        with connect_deliveries_db() as conn:
            conn.execute("UPDATE deliveries SET payload = substr(payload, 1, length(payload) - 4)")
            conn.commit()
        with self.assertLogs("deliveries.retries", level="ERROR"):
            prepare_console_dbs(now=200)
        with connect_deliveries_db() as conn:
            row = conn.execute("SELECT state, last_error, payload FROM deliveries").fetchone()
        self.assertEqual(row, ("failed", "Stored payload cannot be read", None))
        self.mock_alert.assert_called_once()

    def test_alert_that_fails_does_not_stop_the_start(self) -> None:
        self.mock_alert.side_effect = RuntimeError("boom")
        with connect_deliveries_db() as conn:
            conn.execute("UPDATE deliveries SET payload = 'junk'")
            conn.commit()
        with self.assertLogs("deliveries.retries", level="ERROR"):
            self.assertEqual(prepare_console_dbs(now=200), self.admin)


class TestKeyChange(_FilledTestCase):
    def test_everything_goes_to_the_new_key_and_nothing_names_the_old_one(self) -> None:
        self._change_key()
        self.assertEqual(check_previous_key(), USED)
        prepare_console_dbs(now=200)
        self._assert_everything_reads()
        self._assert_nothing_names(TEST_KEY.key_id)
        self._assert_nothing_is_readable()
        self.assertEqual(check_previous_key(), UNUSED)

        # The previous key can now go.
        self.previous_key_path.unlink()
        prepare_console_dbs(now=300)
        self._assert_everything_reads()

    def test_later_start_with_the_previous_key_still_there_reminds(self) -> None:
        self._change_key()
        prepare_console_dbs(now=200)
        with self.assertLogs("relays", level="WARNING") as logs:
            prepare_console_dbs(now=300)
        self.assertIn("make encryption-key FINISH=1", logs.output[0])

    def test_change_interrupted_before_the_deliveries_db_is_finished_by_the_next_start(
        self,
    ) -> None:
        self._change_key()
        with patch(
            "relay_core.console_dbs.encrypt_payloads_of_all_owners",
            side_effect=sqlite3.OperationalError("disk I/O error"),
        ), self.assertRaises(SystemExit):
            prepare_console_dbs(now=200)
        self.assertEqual(check_previous_key(), USED)
        prepare_console_dbs(now=300)
        self._assert_everything_reads()
        self.assertEqual(check_previous_key(), UNUSED)

    def test_change_interrupted_before_a_cleanup_cleans_again(self) -> None:
        """Every value names the new key, but the file still holds the old ones."""
        self._change_key()
        with patch(
            "relay_core.console_dbs.remove_deleted_content",
            side_effect=[None, DeletedContentError("The deliveries db is open")],
        ), self.assertRaisesRegex(SystemExit, "Cannot finish encrypting"):
            prepare_console_dbs(now=200)
        self.assertEqual(check_previous_key(), USED)
        prepare_console_dbs(now=300)
        self._assert_nothing_names(TEST_KEY.key_id)

    def test_damaged_retry_of_the_previous_key_does_not_block_the_change(self) -> None:
        with connect_deliveries_db() as conn:
            conn.execute("UPDATE deliveries SET payload = substr(payload, 1, length(payload) - 4)")
            conn.commit()
        self._change_key()
        with self.assertLogs("deliveries.retries", level="ERROR"):
            prepare_console_dbs(now=200)
        self.assertEqual(check_previous_key(), UNUSED)

    def test_check_answers_used_while_the_relay_still_runs_with_the_old_key(self) -> None:
        with connect_console_db() as conn:
            conn.execute("DELETE FROM notifiers")
            conn.commit()
        self.deliveries_db_path.unlink()
        self._change_key()
        self.assertEqual(check_previous_key(), USED)


class TestBookTradeKeysOfTheDedupDb(_StartTestCase):
    def _fill_dedup_db(self) -> None:
        conn = init_db(self.dedup_db_path)
        mark_book_trade_keys(conn, _IBKR, "ws", [_BOOK_TRADE_KEY])
        mark_processed_batch(conn, ["ibkr:TX1"])
        conn.close()

    def _processed(self, exec_ids: set[str]) -> set[str]:
        conn = init_db(self.dedup_db_path)
        try:
            return get_processed_ids(conn, exec_ids)
        finally:
            conn.close()

    def test_readable_keys_become_hashes_and_processed_fills_stay(self) -> None:
        self._fill_dedup_db()
        prepare_console_dbs(now=100)
        self._assert_nothing_is_readable()
        hashed = f"ibkr:bt:ws:{hash_book_trade_key(_IBKR, _BOOK_TRADE_KEY, TEST_KEY)}"
        self.assertEqual(self._processed({hashed, "ibkr:TX1"}), {hashed, "ibkr:TX1"})

    def test_interrupted_cleanup_is_done_by_the_next_start(self) -> None:
        self._fill_dedup_db()
        with patch(
            "relay_core.console_dbs.remove_deleted_content",
            side_effect=DeletedContentError("The dedup db is open"),
        ), self.assertRaises(SystemExit):
            prepare_console_dbs(now=100)
        with patch("relay_core.console_dbs.remove_deleted_content") as clean:
            prepare_console_dbs(now=200)
            clean.assert_called_once()
            prepare_console_dbs(now=300)
            clean.assert_called_once()

    def test_no_dedup_db_is_made(self) -> None:
        prepare_console_dbs(now=100)
        self.assertFalse(self.dedup_db_path.exists())


class TestLoadedKey(_StartTestCase):
    def test_start_loads_the_current_key(self) -> None:
        write_key_file(self.previous_key_path, OTHER_SECRET)
        prepare_console_dbs(now=100)
        self.assertEqual(loaded_key.get_loaded_key(), TEST_KEY)
        self.assertNotEqual(loaded_key.get_loaded_key(), OTHER_KEY)


if __name__ == "__main__":
    unittest.main()
