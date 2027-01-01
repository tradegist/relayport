"""Unit tests for the jobs that go through every owner's rows."""

from relay_core.console_db.all_owners import (
    encrypt_google_connections_of_all_owners,
    encrypt_notifiers_of_all_owners,
    find_key_ids_of_all_owners,
    list_notifiers_paused_by_relayport_of_all_owners,
    list_owners_of_google_account,
    list_owners_with_enabled_notifier,
    list_quiet_google_connections_of_all_owners,
)
from relay_core.console_db.connection import connect
from relay_core.console_db.google_connections import ENCRYPTED_COLUMNS, OwnedGoogleConnections
from relay_core.console_db.notifiers import (
    NotifierRow,
    OwnedNotifiers,
    RelayPortPause,
    StoreCorruptError,
)
from relay_core.console_db.test_google_connections import (
    GoogleConnectionStoreTestCase,
    make_account,
    save,
)
from relay_core.console_db.test_support import ADMIN_OWNER_ID, USER_OWNER_ID, StoreTestCase
from relay_core.encryption.keys import EncryptionKey, EncryptionKeys
from relay_core.encryption.loaded_key import set_loaded_key
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY
from relay_core.owner_id import OwnerId


class TestEncryptNotifiersOfAllOwners(StoreTestCase):
    def _row(self, notifier_id: str, owner_id: OwnerId) -> NotifierRow:
        return NotifierRow(
            id=notifier_id, owner_id=owner_id, type="webhook", name="Hook", enabled=True,
            relays=None, settings_json='{"url":"u"}', secrets_json='{"secret":"s"}',
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            turned_on_at=None, relayport_pause=None,
        )

    def test_values_of_every_owner_go_to_the_current_key(self) -> None:
        with connect(self.db_path) as conn:
            for notifier_id, owner_id in (("n1", ADMIN_OWNER_ID), ("n2", USER_OWNER_ID)):
                OwnedNotifiers(conn, owner_id).insert_notifier(self._row(notifier_id, owner_id))
            changing = EncryptionKeys(OTHER_KEY, TEST_KEY)
            self.assertEqual(encrypt_notifiers_of_all_owners(conn, changing), 4)
            # The new key alone reads all of it, and there is nothing left to do.
            self.assertEqual(encrypt_notifiers_of_all_owners(conn, EncryptionKeys(OTHER_KEY)), 0)

    def test_plaintext_is_refused(self) -> None:
        with connect(self.db_path) as conn:
            OwnedNotifiers(conn, ADMIN_OWNER_ID).insert_notifier(self._row("n1", ADMIN_OWNER_ID))
            conn.execute("UPDATE notifiers SET settings = '{}'")
            with self.assertRaisesRegex(StoreCorruptError, "Notifier n1: stored settings"):
                encrypt_notifiers_of_all_owners(conn, EncryptionKeys(TEST_KEY))


class TestListNotifiersPausedByRelayPort(StoreTestCase):
    def test_those_of_every_owner_and_none_that_is_on_or_paused_by_hand(self) -> None:
        with connect(self.db_path) as conn:
            for notifier_id, owner_id, is_enabled, paused_at in (
                ("on", ADMIN_OWNER_ID, True, None),
                ("by-hand", ADMIN_OWNER_ID, False, None),
                ("second", ADMIN_OWNER_ID, False, "2027-01-08T00:00:00Z"),
                ("first", USER_OWNER_ID, False, "2027-01-07T00:00:00Z"),
            ):
                pause = None if paused_at is None else RelayPortPause(paused_at, after_days=7)
                OwnedNotifiers(conn, owner_id).insert_notifier(NotifierRow(
                    id=notifier_id, owner_id=owner_id, type="google_sheet", name="Sheet",
                    enabled=is_enabled, relays=None, settings_json="{}", secrets_json="{}",
                    created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                    turned_on_at=None, relayport_pause=pause,
                ))
            self.assertEqual(
                list_notifiers_paused_by_relayport_of_all_owners(conn),
                [(USER_OWNER_ID, "first"), (ADMIN_OWNER_ID, "second")],
            )


class TestEncryptGoogleConnectionsOfAllOwners(GoogleConnectionStoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        save(self.conn, "c1", make_account())
        save(self.conn, "u1", make_account(), owner_id=USER_OWNER_ID)

    def _use_key(self, key: EncryptionKey) -> None:
        set_loaded_key(key)
        self.admins = OwnedGoogleConnections(self.conn, ADMIN_OWNER_ID)

    def test_key_change_brings_every_row_and_its_hash_to_the_new_key(self) -> None:
        changing = EncryptionKeys(OTHER_KEY, TEST_KEY)
        result = encrypt_google_connections_of_all_owners(self.conn, changing)
        self.conn.commit()
        self.assertEqual((result.written_count, result.deleted_ids), (2, []))
        self.assertEqual(find_key_ids_of_all_owners(self.conn), {OTHER_KEY.key_id})
        self._use_key(OTHER_KEY)
        self.assertEqual(self.refresh_token("c1").value, "token-1")
        # The same account is still found: signing in again adds no row, and
        # the other owner's connection still counts.
        self.assertEqual(save(self.conn, "c2", make_account(refresh_token="token-2")), "c1")
        deleted = self.admins.delete_connection("c1")
        assert deleted is not None
        self.assertTrue(deleted.is_account_still_connected)

    def test_nothing_is_written_with_the_key_in_use(self) -> None:
        before = self.conn.execute("SELECT * FROM google_connections").fetchall()
        result = encrypt_google_connections_of_all_owners(self.conn, EncryptionKeys(TEST_KEY))
        self.assertEqual((result.written_count, result.deleted_ids), (0, []))
        self.assertEqual(self.conn.execute("SELECT * FROM google_connections").fetchall(), before)

    def test_a_row_that_cannot_be_read_is_deleted_and_the_others_stay(self) -> None:
        for column in ENCRYPTED_COLUMNS:
            with self.subTest(column=column):
                save(self.conn, "c1", make_account())
                (connection_id,) = self.conn.execute(
                    "SELECT id FROM google_connections WHERE owner_id = ?", (ADMIN_OWNER_ID,),
                ).fetchone()
                self.conn.execute(
                    f"UPDATE google_connections SET {column} = substr({column}, 1, 30)"
                    " WHERE id = ?", (connection_id,),
                )
                result = encrypt_google_connections_of_all_owners(
                    self.conn, EncryptionKeys(TEST_KEY),
                )
                self.conn.commit()
                self.assertEqual(result.deleted_ids, [connection_id])
                self.assertEqual(self.admins.list_connections(), [])
                self.assertEqual(len(self.users.list_connections()), 1)


class TestListQuietGoogleConnections(GoogleConnectionStoreTestCase):
    def test_working_connections_of_every_owner_not_used_since(self) -> None:
        save(self.conn, "c1", make_account("p1"), now=300)
        save(self.conn, "u1", make_account("p1"), owner_id=USER_OWNER_ID, now=100)
        save(self.conn, "c2", make_account("p2"), now=500)
        save(self.conn, "c3", make_account("p3"), now=200)
        self.admins.record_ended("c3", self.refresh_token("c3"), now=250)
        self.assertEqual(
            list_quiet_google_connections_of_all_owners(self.conn, refreshed_before=500),
            [(USER_OWNER_ID, "u1"), (ADMIN_OWNER_ID, "c1")],
        )


class TestOwnersForTheLimits(GoogleConnectionStoreTestCase):
    def _add_notifier(
        self, notifier_id: str, owner_id: OwnerId, *, is_enabled: bool = True,
        notifier_type: str = "google_sheet",
    ) -> None:
        OwnedNotifiers(self.conn, owner_id).insert_notifier(NotifierRow(
            id=notifier_id, owner_id=owner_id, type=notifier_type, name=notifier_id,
            enabled=is_enabled, relays=None, settings_json="{}", secrets_json="{}",
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            turned_on_at=None, relayport_pause=None,
        ))

    def test_owners_with_an_enabled_notifier_of_the_type(self) -> None:
        self._add_notifier("n1", ADMIN_OWNER_ID)
        self._add_notifier("n2", ADMIN_OWNER_ID)
        self._add_notifier("n3", USER_OWNER_ID, is_enabled=False)
        self._add_notifier("n4", USER_OWNER_ID, notifier_type="webhook")
        self.assertEqual(
            list_owners_with_enabled_notifier(self.conn, "google_sheet"), {ADMIN_OWNER_ID},
        )
        self._add_notifier("n5", USER_OWNER_ID)
        self.assertEqual(
            list_owners_with_enabled_notifier(self.conn, "google_sheet"),
            {ADMIN_OWNER_ID, USER_OWNER_ID},
        )

    def test_owners_of_an_account_whose_access_works(self) -> None:
        save(self.conn, "c1", make_account("p1"))
        save(self.conn, "u1", make_account("p1"), owner_id=USER_OWNER_ID)
        save(self.conn, "c2", make_account("p2"))
        account_hash = self.admins.find_account_hash("c1")
        if account_hash is None:
            raise AssertionError("no connection c1")
        self.assertEqual(
            list_owners_of_google_account(self.conn, account_hash),
            {ADMIN_OWNER_ID, USER_OWNER_ID},
        )
        self.admins.record_ended("c1", self.refresh_token("c1"), now=250)
        self.assertEqual(list_owners_of_google_account(self.conn, account_hash), {USER_OWNER_ID})
