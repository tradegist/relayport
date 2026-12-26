"""Unit tests for making the deliveries db from a file without a schema version."""

import hashlib
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path

from relay_core.deliveries.all_owners import encrypt_payloads_of_all_owners
from relay_core.deliveries.migration import (
    deliveries_db_upgrade_steps,
    migrate_legacy_deliveries_db,
)
from relay_core.deliveries.settings import get_legacy_deliveries_db_path
from relay_core.deliveries.store import SCHEMA_VERSION, DeliveryKey, OwnedDeliveries, connect
from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

_IBKR = RelayId("ibkr")
_KRAKEN = RelayId("kraken")

_KEYS = EncryptionKeys(TEST_KEY)

_ADMIN = OwnerId("a" * 32)
_OTHER_OWNER = OwnerId("b" * 32)

_NOW = 1_800_000_000

_COLUMNS_EVERY_LEGACY_FILE_HAS = (
    "delivery_id TEXT NOT NULL, notifier_id TEXT NOT NULL, notifier_name TEXT NOT NULL,"
    " relay TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL,"
    " retry_count INTEGER NOT NULL, last_error TEXT, payload TEXT,"
    " created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, next_attempt_at INTEGER"
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _LegacyFileTestCase(unittest.TestCase):
    """A ``deliveries.db`` sits where the deliveries db is looked for."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "config" / "deliveries.sqlite")
        self.legacy_path = get_legacy_deliveries_db_path(self.db_path)
        self.legacy_path.parent.mkdir(parents=True)

    def _create_legacy(self, *statements: str) -> None:
        conn = sqlite3.connect(str(self.legacy_path))
        for statement in statements:
            conn.execute(statement)
        conn.commit()
        conn.close()

    def _create_legacy_with_every_column(self) -> None:
        self._create_legacy(
            f"CREATE TABLE deliveries ({_COLUMNS_EVERY_LEGACY_FILE_HAS},"
            " is_resent_by_engine INTEGER NOT NULL DEFAULT 0,"
            " has_debug_override INTEGER NOT NULL DEFAULT 0,"
            " PRIMARY KEY (delivery_id, notifier_id))",
            "CREATE INDEX deliveries_by_state ON deliveries (state, next_attempt_at)",
            "CREATE INDEX deliveries_by_notifier ON deliveries (notifier_id, updated_at)",
            "INSERT INTO deliveries VALUES"
            f" ('d1', 'n1', 'Prod hook', 'ibkr', 'delivered', 1, 0, NULL, NULL,"
            f"  {_NOW - 300}, {_NOW - 300}, NULL, 0, 0),"
            f" ('d2', 'n1', 'Prod hook', 'kraken', 'retrying', 2, 1, 'HTTP 503', '{{\"p\":1}}',"
            f"  {_NOW - 200}, {_NOW - 100}, {_NOW + 60}, 0, 1),"
            f" ('d3', 'n2', 'Sheet', 'ibkr', 'failed', 1, 0, 'HTTP 503', NULL,"
            f"  {_NOW - 50}, {_NOW - 50}, NULL, 1, 0)",
        )

    def _rows(self) -> dict[str, dict[str, object]]:
        with connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            return {
                row["delivery_id"]: dict(row) for row in conn.execute("SELECT * FROM deliveries")
            }


class TestMigrateLegacyDeliveriesDb(_LegacyFileTestCase):
    def test_every_row_goes_to_the_owner_with_its_relay_and_values(self) -> None:
        self._create_legacy_with_every_column()
        self.assertTrue(migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path))
        rows = self._rows()
        self.assertEqual(set(rows), {"d1", "d2", "d3"})
        self.assertEqual({row["owner_id"] for row in rows.values()}, {_ADMIN})
        self.assertEqual(
            {delivery_id: row["relay_id"] for delivery_id, row in rows.items()},
            {"d1": "ibkr", "d2": "kraken", "d3": "ibkr"},
        )
        retrying = rows["d2"]
        self.assertEqual(
            (
                retrying["notifier_id"], retrying["notifier_name"], retrying["state"],
                retrying["attempts"], retrying["retry_count"], retrying["last_error"],
                retrying["created_at"], retrying["updated_at"],
                retrying["next_attempt_at"], retrying["is_resent_by_engine"],
                retrying["has_debug_override"],
            ),
            (
                "n1", "Prod hook", "retrying", 2, 1, "HTTP 503",
                _NOW - 200, _NOW - 100, _NOW + 60, 0, 1,
            ),
        )
        self.assertEqual(rows["d3"]["is_resent_by_engine"], 1)

    def test_payload_is_encrypted_for_its_owner_and_not_readable_in_the_file(self) -> None:
        self._create_legacy_with_every_column()
        migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path)
        self.assertNotIn(b'{"p":1}', Path(self.db_path).read_bytes())
        with connect(self.db_path) as conn:
            payload = OwnedDeliveries(conn, _ADMIN).get_retry_payload(
                DeliveryKey(relay_id=_KRAKEN, delivery_id="d2", notifier_id="n1"),
            )
        self.assertEqual(payload, '{"p":1}')

    def test_a_delivery_made_before_is_still_known_as_made(self) -> None:
        """So that a re-sent payload skips the notifier that already has it."""
        self._create_legacy_with_every_column()
        migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path)
        with connect(self.db_path) as conn:
            admins = OwnedDeliveries(conn, _ADMIN)
            self.assertEqual(admins.get_delivery_states(_IBKR, "d1"), {"n1": "delivered"})
            self.assertEqual(admins.get_delivery_states(_KRAKEN, "d2"), {"n1": "retrying"})

    def test_nobody_else_gets_the_rows(self) -> None:
        self._create_legacy_with_every_column()
        migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path)
        with connect(self.db_path) as conn:
            others = OwnedDeliveries(conn, _OTHER_OWNER)
            self.assertEqual(others.get_delivery_states(_IBKR, "d1"), {})
            self.assertEqual(others.count_deliveries_by_notifier(_NOW), {})

    def test_legacy_table_without_the_later_columns(self) -> None:
        """A row from before a column existed never had it set."""
        self._create_legacy(
            f"CREATE TABLE deliveries ({_COLUMNS_EVERY_LEGACY_FILE_HAS},"
            " PRIMARY KEY (delivery_id, notifier_id))",
            "INSERT INTO deliveries VALUES ('d0', 'n1', 'n', 'ibkr', 'failed', 1, 0,"
            f" 'HTTP 400', NULL, {_NOW}, {_NOW}, NULL)",
        )
        self.assertTrue(migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path))
        row = self._rows()["d0"]
        self.assertEqual((row["is_resent_by_engine"], row["has_debug_override"]), (0, 0))
        self.assertEqual((row["owner_id"], row["relay_id"]), (_ADMIN, "ibkr"))

    def test_legacy_file_without_the_table(self) -> None:
        self._create_legacy("CREATE TABLE unrelated (x INTEGER)")
        self.assertTrue(migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path))
        self.assertEqual(self._rows(), {})

    def test_table_this_build_does_not_know_is_not_carried_over(self) -> None:
        self._create_legacy_with_every_column()
        self._create_legacy("CREATE TABLE unrelated (x INTEGER)")
        migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path)
        with connect(self.db_path) as conn:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
        self.assertEqual(tables, {"deliveries", "deliveries_meta"})

    def test_result_is_a_deliveries_db_of_this_version_with_no_leftover_table(self) -> None:
        self._create_legacy_with_every_column()
        migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path)
        with connect(self.db_path) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            indexes = {
                row[0]: row[1]
                for row in conn.execute(
                    "SELECT name, tbl_name FROM sqlite_master"
                    " WHERE type = 'index' AND name LIKE 'deliveries_by_%'",
                )
            }
        self.assertEqual(tables, {"deliveries", "deliveries_meta"})
        self.assertEqual(
            indexes, {"deliveries_by_state": "deliveries", "deliveries_by_notifier": "deliveries"},
        )

    def test_legacy_file_is_left_byte_for_byte(self) -> None:
        self._create_legacy_with_every_column()
        before = _sha256(self.legacy_path)
        migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path)
        self.assertEqual(_sha256(self.legacy_path), before)

    def test_deliveries_db_is_owner_only(self) -> None:
        self._create_legacy_with_every_column()
        migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path)
        self.assertEqual(stat.S_IMODE(Path(self.db_path).stat().st_mode), 0o600)

    def test_an_existing_deliveries_db_is_not_replaced(self) -> None:
        self._create_legacy_with_every_column()
        with connect(self.db_path):
            pass
        self.assertFalse(migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path))
        self.assertEqual(self._rows(), {})

    def test_nothing_is_made_without_a_legacy_file(self) -> None:
        self.assertFalse(migrate_legacy_deliveries_db(_ADMIN, _KEYS, self.db_path))
        self.assertFalse(Path(self.db_path).exists())


class TestUpgradeFromVersion1(unittest.TestCase):
    _KEY = DeliveryKey(relay_id=_IBKR, delivery_id="d1", notifier_id="n1")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "deliveries.sqlite")
        with connect(self.db_path) as conn:
            for owner_id in (_ADMIN, _OTHER_OWNER):
                OwnedDeliveries(conn, owner_id).record_send_outcome(
                    self._KEY, notifier_name="n", state="retrying", attempts=1, error=None,
                    now=_NOW, payload_json="{}", next_attempt_at=_NOW,
                )

    def _make_version_1(self) -> None:
        with connect(self.db_path) as conn:
            conn.execute("DROP TABLE deliveries_meta")
            conn.execute("UPDATE deliveries SET payload = '{\"account\":\"UXXXXXXX\"}'")
            conn.execute("PRAGMA user_version = 1")
            conn.commit()

    def test_payloads_are_encrypted_and_no_copy_is_left_in_any_file(self) -> None:
        self._make_version_1()
        with connect(self.db_path, upgrade_steps=deliveries_db_upgrade_steps(_KEYS)) as conn:
            for path in Path(self.db_path).parent.iterdir():
                self.assertNotIn(b"UXXXXXXX", path.read_bytes(), path.name)
            for owner_id in (_ADMIN, _OTHER_OWNER):
                self.assertEqual(
                    OwnedDeliveries(conn, owner_id).get_retry_payload(self._KEY),
                    '{"account":"UXXXXXXX"}',
                )
            self.assertEqual(conn.execute("SELECT * FROM deliveries_meta").fetchall(), [])

    def test_unreadable_payload_is_reported_and_the_others_are_encrypted(self) -> None:
        with connect(self.db_path) as conn:
            conn.execute(
                "UPDATE deliveries SET payload ="
                " (SELECT payload FROM deliveries WHERE owner_id = ?) WHERE owner_id = ?",
                (_ADMIN, _OTHER_OWNER),
            )
            result = encrypt_payloads_of_all_owners(
                conn, EncryptionKeys(OTHER_KEY, TEST_KEY), accepts_plaintext=False,
            )
        self.assertEqual(result.written_count, 1)
        self.assertEqual([retry.owner_id for retry in result.unreadable], [_OTHER_OWNER])


if __name__ == "__main__":
    unittest.main()
