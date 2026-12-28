"""Unit tests for the stored Google connections."""

import sqlite3

from relay_core.console_db.connection import connect
from relay_core.console_db.google_connections import (
    ENCRYPTED_COLUMNS,
    OwnedGoogleConnections,
    OwnerNotFoundError,
    SignedInAccount,
    StoredRefreshToken,
    TooManyGoogleConnectionsError,
    hash_google_account_id,
)
from relay_core.console_db.notifiers import StoreCorruptError
from relay_core.console_db.test_support import (
    ADMIN_ID,
    ADMIN_OWNER_ID,
    USER_ID,
    USER_OWNER_ID,
    StoreTestCase,
    insert_user,
)
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY
from relay_core.owner_id import OwnerId

EMAIL = "person@example.com"


def make_account(
    account_id: str = "permission-1", *, email: str = EMAIL, refresh_token: str = "token-1",
) -> SignedInAccount:
    return SignedInAccount(google_account_id=account_id, email=email, refresh_token=refresh_token)


def save(
    conn: sqlite3.Connection, connection_id: str, account: SignedInAccount,
    *, owner_id: OwnerId = ADMIN_OWNER_ID, max_connections: int = 3, now: int = 100,
) -> str:
    return OwnedGoogleConnections(conn, owner_id).save_connection(
        account, id_if_new=connection_id, max_connections=max_connections, now=now,
    )


class GoogleConnectionStoreTestCase(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        opened = connect(self.db_path)
        self.conn = opened.__enter__()
        self.addCleanup(opened.__exit__, None, None, None)
        insert_user(self.conn, ADMIN_ID, sign_in_name="admin", is_admin=True)
        insert_user(self.conn, USER_ID)
        self.admins = OwnedGoogleConnections(self.conn, ADMIN_OWNER_ID)
        self.users = OwnedGoogleConnections(self.conn, USER_OWNER_ID)

    def refresh_token(self, connection_id: str) -> StoredRefreshToken:
        token = self.admins.get_refresh_token(connection_id)
        if token is None:
            raise AssertionError(f"no connection {connection_id}")
        return token


class TestSaveConnection(GoogleConnectionStoreTestCase):
    def test_new_account(self) -> None:
        self.assertEqual(save(self.conn, "c1", make_account()), "c1")
        (row,) = self.admins.list_connections()
        self.assertEqual(
            (row.id, row.email, row.created_at, row.connected_at, row.refreshed_at, row.ended_at),
            ("c1", EMAIL, 100, 100, 100, None),
        )
        self.assertNotIn(EMAIL, repr(row))
        self.assertEqual(self.refresh_token("c1").value, "token-1")
        self.assertNotIn("token-1", repr(self.refresh_token("c1")))

    def test_same_account_again_replaces_the_token_and_repairs_the_connection(self) -> None:
        save(self.conn, "c1", make_account())
        self.admins.record_ended("c1", self.refresh_token("c1"), now=150)
        renewed = make_account(email="new-name@example.com", refresh_token="token-2")
        self.assertEqual(save(self.conn, "c2", renewed, now=200), "c1")
        (row,) = self.admins.list_connections()
        self.assertEqual(
            (row.email, row.created_at, row.connected_at, row.refreshed_at, row.ended_at),
            ("new-name@example.com", 100, 200, 200, None),
        )
        self.assertEqual(self.refresh_token("c1").value, "token-2")

    def test_limit_counts_the_owners_accounts_only(self) -> None:
        for number in (1, 2):
            save(self.conn, f"c{number}", make_account(f"p{number}"), max_connections=2)
        save(self.conn, "u1", make_account("p3"), owner_id=USER_OWNER_ID, max_connections=2)
        with self.assertRaises(TooManyGoogleConnectionsError):
            save(self.conn, "c3", make_account("p3"), max_connections=2)
        self.assertEqual(len(self.admins.list_connections()), 2)
        # A known account takes no new place.
        self.assertEqual(save(self.conn, "c4", make_account("p1"), max_connections=2), "c1")

    def test_nothing_is_stored_for_a_deleted_user(self) -> None:
        with self.assertRaises(OwnerNotFoundError):
            save(self.conn, "c1", make_account(), owner_id=OwnerId("gone"))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM google_connections").fetchone()[0], 0,
        )

    def test_nothing_readable_is_stored(self) -> None:
        save(self.conn, "c1", make_account())
        (raw,) = self.conn.execute("SELECT * FROM google_connections").fetchall()
        for secret in (EMAIL, "permission-1", "token-1"):
            self.assertNotIn(secret, str(raw))

    def test_two_owners_share_the_hash_of_an_account(self) -> None:
        """It is what finds the same account again, across owners."""
        save(self.conn, "c1", make_account())
        save(self.conn, "u1", make_account(), owner_id=USER_OWNER_ID)
        hashes = {
            row[0] for row in
            self.conn.execute("SELECT google_account_hash FROM google_connections")
        }
        self.assertEqual(hashes, {hash_google_account_id("permission-1")})

    def test_hash_needs_the_key(self) -> None:
        """Without it, a stolen file would tell whose accounts are in it."""
        self.assertNotEqual(
            hash_google_account_id("permission-1", TEST_KEY),
            hash_google_account_id("permission-1", OTHER_KEY),
        )


class TestRenewConnection(GoogleConnectionStoreTestCase):
    def test_same_account(self) -> None:
        save(self.conn, "c1", make_account())
        self.assertTrue(
            self.admins.renew_connection("c1", make_account(refresh_token="token-2"), now=200),
        )
        self.assertEqual(self.refresh_token("c1").value, "token-2")

    def test_another_account_changes_nothing(self) -> None:
        save(self.conn, "c1", make_account())
        other = make_account("permission-2", refresh_token="token-2")
        self.assertFalse(self.admins.renew_connection("c1", other, now=200))
        self.assertEqual(self.refresh_token("c1").value, "token-1")

    def test_missing_connection_is_not_created(self) -> None:
        self.assertFalse(self.admins.renew_connection("c1", make_account(), now=200))
        self.assertEqual(self.admins.list_connections(), [])


class TestRecordEnded(GoogleConnectionStoreTestCase):
    def test_ends_with_the_refused_token(self) -> None:
        save(self.conn, "c1", make_account())
        self.assertTrue(self.admins.record_ended("c1", self.refresh_token("c1"), now=150))
        self.assertEqual(self.admins.list_connections()[0].ended_at, 150)

    def test_a_token_replaced_meanwhile_keeps_the_connection(self) -> None:
        """A refresh that began before a reconnect must not end the new one."""
        save(self.conn, "c1", make_account())
        refused = self.refresh_token("c1")
        save(self.conn, "c1", make_account(refresh_token="token-2"))
        self.assertFalse(self.admins.record_ended("c1", refused, now=150))
        self.assertIsNone(self.admins.list_connections()[0].ended_at)


class TestDeleteConnection(GoogleConnectionStoreTestCase):
    def test_last_connection_of_an_account(self) -> None:
        save(self.conn, "c1", make_account())
        save(self.conn, "u1", make_account("permission-2"), owner_id=USER_OWNER_ID)
        deleted = self.admins.delete_connection("c1")
        assert deleted is not None
        self.assertEqual(deleted.refresh_token, "token-1")
        self.assertNotIn("token-1", repr(deleted))
        self.assertFalse(deleted.is_account_still_connected)
        self.assertEqual(self.admins.list_connections(), [])

    def test_account_another_user_connected_too(self) -> None:
        save(self.conn, "c1", make_account())
        save(self.conn, "u1", make_account(), owner_id=USER_OWNER_ID)
        first, second = self.admins.delete_connection("c1"), self.users.delete_connection("u1")
        assert first is not None and second is not None
        self.assertTrue(first.is_account_still_connected)
        self.assertFalse(second.is_account_still_connected)

    def test_damaged_token_does_not_prevent_it(self) -> None:
        save(self.conn, "c1", make_account())
        self.conn.execute("UPDATE google_connections SET refresh_token = 'junk'")
        self.conn.commit()
        deleted = self.admins.delete_connection("c1")
        assert deleted is not None
        self.assertIsNone(deleted.refresh_token)
        self.assertEqual(self.admins.list_connections(), [])


class TestConnectionOfAnotherOwner(GoogleConnectionStoreTestCase):
    def test_is_not_found_and_not_changed(self) -> None:
        save(self.conn, "c1", make_account())
        token = self.refresh_token("c1")
        before = self.conn.execute("SELECT * FROM google_connections").fetchall()
        self.assertEqual(self.users.list_connections(), [])
        self.assertIsNone(self.users.get_connection("c1"))
        self.assertIsNone(self.users.find_account_hash("c1"))
        self.assertIsNone(self.users.get_refresh_token("c1"))
        self.assertFalse(self.users.renew_connection("c1", make_account(), now=200))
        self.users.record_refreshed("c1", now=200)
        self.assertFalse(self.users.record_ended("c1", token, now=200))
        self.assertIsNone(self.users.delete_connection("c1"))
        self.assertEqual(self.conn.execute("SELECT * FROM google_connections").fetchall(), before)

    def test_encrypted_value_copied_to_another_row_is_refused(self) -> None:
        save(self.conn, "c1", make_account())
        save(self.conn, "u1", make_account("p2", refresh_token="t2"), owner_id=USER_OWNER_ID)
        for column in ENCRYPTED_COLUMNS:
            self.conn.execute(
                f"UPDATE google_connections SET {column} ="
                f" (SELECT {column} FROM google_connections WHERE id = 'c1') WHERE id = 'u1'",
            )
        with self.assertRaises(StoreCorruptError):
            self.users.get_refresh_token("u1")
        with self.assertRaises(StoreCorruptError) as ctx:
            self.users.list_connections()
        self.assertNotIn(EMAIL, str(ctx.exception))
