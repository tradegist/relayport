"""Unit tests for the jobs that go through every owner's notifiers."""

from relay_core.console_db.all_owners import encrypt_notifiers_of_all_owners
from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers, StoreCorruptError
from relay_core.console_db.test_support import ADMIN_OWNER_ID, USER_OWNER_ID, StoreTestCase
from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.test_support import OTHER_KEY, TEST_KEY
from relay_core.owner_id import OwnerId


class TestEncryptNotifiersOfAllOwners(StoreTestCase):
    def _row(self, notifier_id: str, owner_id: OwnerId) -> NotifierRow:
        return NotifierRow(
            id=notifier_id, owner_id=owner_id, type="webhook", name="Hook", enabled=True,
            relays=None, settings_json='{"url":"u"}', secrets_json='{"secret":"s"}',
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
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
