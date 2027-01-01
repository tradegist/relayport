"""Unit tests for the start of the web console's databases, on real files."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relay_core.console_db.connection import SCHEMA_VERSION
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.google_connections import OwnedGoogleConnections, SignedInAccount
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers
from relay_core.console_db.users import get_admin, owner_id_of_user
from relay_core.console_dbs import delete_latest_trades_of_relays_not_loaded, prepare_console_dbs
from relay_core.dedup import get_processed_ids, init_db, mark_book_trade_keys, mark_processed_batch
from relay_core.dedup.hashed_book_trade_keys import hash_book_trade_key
from relay_core.deliveries.latest_trades import OwnedLatestTrades
from relay_core.deliveries.store import DeliveryKey, OwnedDeliveries
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.trade_queue.code_error import CodeErrorDetail
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue, TradesToQueue
from relay_core.encryption import loaded_key
from relay_core.encryption.key_file import KEY_FILE_NAME, PREVIOUS_KEY_FILE_NAME
from relay_core.encryption.test_support import (
    OTHER_KEY,
    OTHER_SECRET,
    TEST_KEY,
    TEST_SECRET,
    write_key_file,
)
from relay_core.owner_id import OwnerId
from relay_core.previous_key_check import UNUSED, USED, check_previous_key
from relay_core.relay_id import RelayId
from relay_core.versioned_db import DeletedContentError
from shared import BuySell, Trade

_IBKR = RelayId("ibkr")
_DELIVERY = DeliveryKey(relay_id=_IBKR, delivery_id="d2", notifier_id="n1")
_WAITING_DELIVERY = DeliveryKey(relay_id=_IBKR, delivery_id="d3", notifier_id="n2")

_SECRET = "0123456789abcdef-signing-key"
_ACCOUNT = "UXXXXXXX"
_ERROR_DETAIL = f"ReferenceError: {_ACCOUNT} is not defined"
_CODE_ERROR = CodeErrorDetail("The code crashed", _ERROR_DETAIL, 1, (), ())
_GOOGLE_EMAIL = "person@google.example.com"
_GOOGLE_TOKEN = "1//refresh-token-value"
_LATEST_TRADE = Trade(
    source="flex", symbol="AAPL", assetClass="equity", side=BuySell.BUY,
    volume=1, price=100, cost=100, fee=0, orderId="ORD1", timestamp="2026-01-02T10:00:00",
    execIds=["TX1"], fillCount=1, raw={"accountId": _ACCOUNT},
)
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
        google_alert_patcher = patch("relay_core.console_dbs.send_alert")
        self.mock_google_alert = google_alert_patcher.start()
        self.addCleanup(google_alert_patcher.stop)
        # The start loads the key itself, from the file.
        loaded_key._reset()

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
                for value in (_SECRET, "example.com", _ACCOUNT, _GOOGLE_TOKEN):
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

    def test_file_of_another_version_stops_the_start_and_is_left_as_it_is(self) -> None:
        for path, name in (
            (self.deliveries_db_path, "The deliveries db"), (self.console_db_path, "The console db"),
        ):
            for version, reason in ((99, "has schema version 99"), (1, "has schema version 1"),
                                    (0, "no schema version")):
                with self.subTest(name=name, version=version):
                    prepare_console_dbs(now=100)
                    conn = sqlite3.connect(str(path))
                    conn.execute(f"PRAGMA user_version = {version}")
                    conn.close()
                    with self.assertRaises(SystemExit) as ctx:
                        prepare_console_dbs(now=200)
                    message = str(ctx.exception)
                    self.assertIn(name, message)
                    self.assertIn(reason, message)
                    self.assertIn("delete the file", message)
                    self.assertIn("turns the latest trade of every relay back on", message)
                    for env_var, default_file_name in (
                        ("CONSOLE_DB_PATH", "console.sqlite"),
                        ("DELIVERIES_DB_PATH", "deliveries.sqlite"),
                    ):
                        self.assertIn(f"the file {env_var} names ({default_file_name}", message)
                    self.assertNotIn(str(self.dir), message)
                    conn = sqlite3.connect(str(path))
                    found = conn.execute("PRAGMA user_version").fetchone()[0]
                    conn.close()
                    self.assertEqual(found, version)

                    # What the message says to do.
                    for file in self.dir.glob(f"{path.name}*"):
                        file.unlink()
                    prepare_console_dbs(now=300)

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
    """A deployment that already ran, with one notifier, one Google account,
    one queued retry, one latest trade, and one delivery that waits in the
    trade queue after a failure of the code."""

    def setUp(self) -> None:
        super().setUp()
        self.admin = prepare_console_dbs(now=100)
        with connect_console_db() as conn:
            OwnedNotifiers(conn, self.admin).insert_notifier(NotifierRow(
                id="n1", owner_id=self.admin, type="webhook", name="Prod hook", enabled=True,
                relays=None, settings_json='{"url":"https://example.com/hook"}',
                secrets_json=f'{{"secret":"{_SECRET}"}}',
                created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                turned_on_at=None, relayport_pause=None,
            ))
            OwnedGoogleConnections(conn, self.admin).save_connection(
                SignedInAccount("permission-1", _GOOGLE_EMAIL, _GOOGLE_TOKEN),
                id_if_new="g1", max_connections=3, now=100,
            )
        with connect_deliveries_db() as conn:
            OwnedDeliveries(conn, self.admin).record_send_outcome(
                _DELIVERY, notifier_name="Prod hook", state="retrying", attempts=1,
                error="HTTP 503", now=100, payload_json=f'{{"account":"{_ACCOUNT}"}}',
                next_attempt_at=160,
            )
            self._record_latest_trade(conn)
            trade_queue = OwnedTradeQueue(conn, self.admin)
            trade_queue.queue_trades([TradesToQueue(
                key=_WAITING_DELIVERY, notifier_name="Sheet", broker="ibkr",
                trades=[_LATEST_TRADE], keep_until=100 + 7 * 86400, has_debug_override=False,
            )], now=100)
            trade_queue.record_failure(
                _WAITING_DELIVERY, error="Code failed", owner_detail=_ERROR_DETAIL,
                next_attempt_at=160, try_round=0, now=100,
            )
            trade_queue.record_code_error("n2", _CODE_ERROR, try_round=0, now=100)
        loaded_key._reset()

    def _record_latest_trade(
        self, conn: sqlite3.Connection, relay_id: RelayId = _IBKR, *, is_made_up: bool = False,
    ) -> None:
        OwnedLatestTrades(conn, self.admin).record_trade(
            relay_id, _LATEST_TRADE, executed_at=100, is_made_up=is_made_up,
        )

    def _latest_trades(self) -> dict[str, Trade]:
        with connect_deliveries_db() as conn:
            return {
                latest.relay_id: latest.trade
                for latest in OwnedLatestTrades(conn, self.admin).list_latest_trades()
            }

    def _change_key(self) -> None:
        write_key_file(self.key_path, OTHER_SECRET)
        write_key_file(self.previous_key_path, TEST_SECRET)

    def _assert_everything_reads(self) -> None:
        self.assertEqual(self._notifier_ids_of(self.admin), ["n1"])
        self.assertEqual(self._retry_payload(self.admin), f'{{"account":"{_ACCOUNT}"}}')
        self.assertEqual(self._latest_trades(), {"ibkr": _LATEST_TRADE})
        with connect_deliveries_db() as conn:
            code_error = OwnedTradeQueue(conn, self.admin).find_code_error("n2")
        self.assertEqual(None if code_error is None else code_error.detail, _CODE_ERROR)
        with connect_console_db() as conn:
            connections = OwnedGoogleConnections(conn, self.admin)
            self.assertEqual(
                [(row.id, row.email) for row in connections.list_connections()],
                [("g1", _GOOGLE_EMAIL)],
            )
            token = connections.get_refresh_token("g1")
        self.assertEqual(None if token is None else token.value, _GOOGLE_TOKEN)

    def _assert_nothing_names(self, key_id: str) -> None:
        for path in self.dir.iterdir():
            self.assertNotIn(key_id.encode(), path.read_bytes(), path.name)


class TestWaitingPartThatCannotBeRead(_FilledTestCase):
    def test_part_is_deleted_at_the_start_and_nothing_of_it_stays_in_a_file(self) -> None:
        with connect_deliveries_db() as conn:
            (stored,) = conn.execute("SELECT trades FROM trade_queue_parts").fetchone()
            conn.execute("UPDATE trade_queue_parts SET trades = substr(trades, 1, 60) || 'AAAA'")
            conn.commit()
        marker = stored[20:60].encode()
        self.assertTrue(any(marker in path.read_bytes() for path in self.dir.iterdir()))
        prepare_console_dbs(now=200)
        with connect_deliveries_db() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM trade_queue_parts").fetchone(), (0,),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT state, lost_trade_count, is_loss_reported FROM deliveries"
                    " WHERE delivery_id = 'd3'",
                ).fetchone(),
                ("failed", 1, 0),
            )
        for path in self.dir.iterdir():
            self.assertNotIn(marker, path.read_bytes(), path.name)


class TestLaterStart(_FilledTestCase):
    def test_everything_is_still_there_and_belongs_to_the_admin(self) -> None:
        self.assertEqual(prepare_console_dbs(now=200), self.admin)
        self._assert_everything_reads()

    def test_plaintext_put_into_a_file_is_refused_whatever_its_version(self) -> None:
        """Nothing authenticates the version a file says it has."""
        for version in (SCHEMA_VERSION - 1, SCHEMA_VERSION):
            with self.subTest(version=version):
                conn = sqlite3.connect(str(self.console_db_path))
                conn.execute("UPDATE notifiers SET settings = '{}'")
                conn.execute(f"PRAGMA user_version = {version}")
                conn.commit()
                conn.close()
                with self.assertRaises(SystemExit):
                    prepare_console_dbs(now=200)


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
            conn.execute("DELETE FROM google_connections")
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


    def test_damaged_google_connection_is_deleted_with_an_alert_and_the_start_goes_on(
        self,
    ) -> None:
        with connect_console_db() as conn:
            conn.execute("UPDATE google_connections SET email = 'junk'")
            conn.commit()
        with self.assertLogs("relays", level="ERROR") as logs:
            prepare_console_dbs(now=200)
        self.assertIn("g1", logs.output[0])
        self.assertEqual(self._notifier_ids_of(self.admin), ["n1"])
        with connect_console_db() as conn:
            self.assertEqual(
                OwnedGoogleConnections(conn, self.admin).list_connections(), [],
            )
        self.mock_google_alert.assert_called_once()
        self.assertIn("g1", self.mock_google_alert.call_args.kwargs["body"])
        # Told once, not at every start.
        prepare_console_dbs(now=300)
        self.mock_google_alert.assert_called_once()


    def test_damaged_latest_trade_is_deleted_without_an_alert_and_the_start_goes_on(
        self,
    ) -> None:
        with connect_deliveries_db() as conn:
            conn.execute("UPDATE latest_trades SET trade = substr(trade, 1, length(trade) - 4)")
            conn.commit()
        with self.assertLogs("relays", level="ERROR") as logs:
            self.assertEqual(prepare_console_dbs(now=200), self.admin)
        self.assertEqual(
            logs.output,
            ["ERROR:relays:[ibkr] The latest trade from flex could not be read and was deleted"],
        )
        with connect_deliveries_db() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM latest_trades").fetchone(), (0,),
            )
        self.mock_alert.assert_not_called()
        self.mock_google_alert.assert_not_called()


class TestLatestTradesAtTheStart(_FilledTestCase):
    def test_made_up_ones_are_deleted_and_the_real_ones_stay(self) -> None:
        loaded_key.set_loaded_key(TEST_KEY)
        with connect_deliveries_db() as conn:
            self._record_latest_trade(conn, RelayId("kraken"), is_made_up=True)
        prepare_console_dbs(now=200)
        self.assertEqual(set(self._latest_trades()), {"ibkr"})

    def test_those_of_a_relay_that_is_not_loaded_are_deleted_but_not_its_setting(self) -> None:
        prepare_console_dbs(now=200)
        kraken = RelayId("kraken")
        with connect_deliveries_db() as conn:
            self._record_latest_trade(conn, kraken)
            OwnedLatestTrades(conn, self.admin).set_keeps_latest_trade(RelayId("off"), False)
        delete_latest_trades_of_relays_not_loaded(self.admin, [kraken])
        self.assertEqual(set(self._latest_trades()), {"kraken"})
        with connect_deliveries_db() as conn:
            self.assertEqual(
                OwnedLatestTrades(conn, self.admin).find_relays_keeping_none(), {"off"},
            )

    def test_failure_to_delete_them_does_not_stop_the_start(self) -> None:
        prepare_console_dbs(now=200)
        self.deliveries_db_path.write_bytes(b"not a database" * 100)
        with self.assertLogs("relays", level="ERROR") as logs:
            delete_latest_trades_of_relays_not_loaded(self.admin, [])
        self.assertIn("(DatabaseError)", logs.output[0])
        self.assertNotIn(str(self.dir), logs.output[0])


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
            conn.execute("DELETE FROM google_connections")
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
