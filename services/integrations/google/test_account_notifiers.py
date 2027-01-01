"""Unit tests for finding the notifiers that write through a Google account."""

import unittest.mock

from integrations.google.account_notifiers import (
    MAX_FILES_OF_A_RECONNECTION,
    find_files_to_ask_for,
    list_notifiers_by_connection,
    list_notifiers_of_connection,
)
from integrations.google.test_connections import GoogleConnectionsTestCase
from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers, StoreCorruptError
from relay_core.console_db.test_support import ADMIN_OWNER_ID, USER_OWNER_ID
from relay_core.encryption.stored_value import decrypt_value
from relay_core.notifier.google_sheet.test_support import make_record


class TestListNotifiers(GoogleConnectionsTestCase):
    def test_by_connection_and_of_one_owner(self) -> None:
        for notifier_id, owner_id, connection_id in (
            ("s1", ADMIN_OWNER_ID, "c1"), ("s2", ADMIN_OWNER_ID, "c2"),
            ("s3", ADMIN_OWNER_ID, "c1"), ("s4", USER_OWNER_ID, "c1"),
        ):
            self.store_notifier(make_record(
                notifier_id, owner_id=owner_id, connection_id=connection_id,
            ))
        found = {
            connection_id: [notifier.id for notifier in notifiers]
            for connection_id, notifiers in list_notifiers_by_connection(ADMIN_OWNER_ID).items()
        }
        self.assertEqual(found, {"c1": ["s1", "s3"], "c2": ["s2"]})
        self.assertEqual(
            [notifier.id for notifier in list_notifiers_of_connection(USER_OWNER_ID, "c1")],
            ["s4"],
        )
        self.assertEqual(list_notifiers_of_connection(USER_OWNER_ID, "c2"), [])

    def test_webhooks_are_left_out(self) -> None:
        self._store_webhook("w1")
        self.assertEqual(list_notifiers_by_connection(ADMIN_OWNER_ID), {})

    def test_notifiers_of_another_type_are_not_decrypted(self) -> None:
        self._store_webhook("w1")
        self.store_notifier(make_record("s1", owner_id=ADMIN_OWNER_ID, connection_id="c1"))
        with unittest.mock.patch(
            "relay_core.console_db.notifiers.decrypt_value", wraps=decrypt_value,
        ) as decrypt:
            found = list_notifiers_by_connection(ADMIN_OWNER_ID)
        self.assertEqual([notifier.id for notifier in found["c1"]], ["s1"])
        self.assertEqual(
            [call.args[1].row_key for call in decrypt.call_args_list], [("s1",), ("s1",)],
        )

    def test_damaged_notifier_of_another_type_hides_none(self) -> None:
        self._store_webhook("w1")
        self.store_notifier(make_record("s1", owner_id=ADMIN_OWNER_ID, connection_id="c1"))
        self._damage_secrets("w1")
        self.assertEqual(
            [notifier.id for notifier in list_notifiers_of_connection(ADMIN_OWNER_ID, "c1")],
            ["s1"],
        )

    def test_damaged_sheet_notifier_fails_the_read(self) -> None:
        self.store_notifier(make_record("s1", owner_id=ADMIN_OWNER_ID, connection_id="c1"))
        self.store_notifier(make_record("s2", owner_id=ADMIN_OWNER_ID, connection_id="c2"))
        self._damage_secrets("s2")
        with self.assertRaises(StoreCorruptError):
            list_notifiers_of_connection(ADMIN_OWNER_ID, "c1")

    def _store_webhook(self, notifier_id: str) -> None:
        with connect() as conn:
            OwnedNotifiers(conn, ADMIN_OWNER_ID).insert_notifier(NotifierRow(
                id=notifier_id, owner_id=ADMIN_OWNER_ID, type="webhook", name="Webhook",
                enabled=True, relays=None, settings_json='{"url": "https://example.com/hook"}',
                secrets_json='{"secret": "test-signing-secret-value"}',
                created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                turned_on_at=None, relayport_pause=None,
            ))

    def _damage_secrets(self, notifier_id: str) -> None:
        with connect() as conn:
            conn.execute("UPDATE notifiers SET secrets = 'damaged' WHERE id = ?", (notifier_id,))
            conn.commit()


class TestFindFilesToAskFor(GoogleConnectionsTestCase):
    def test_each_once_and_those_of_enabled_notifiers_first(self) -> None:
        notifiers = [
            make_record(owner_id=ADMIN_OWNER_ID, file_id=file_id, enabled=enabled)
            for file_id, enabled in (
                ("paused", False), ("both", False), ("first", True), ("both", True),
                ("first", True),
            )
        ]
        self.assertEqual(find_files_to_ask_for(notifiers), ["first", "both", "paused"])

    def test_not_more_than_the_limit(self) -> None:
        notifiers = [
            make_record(owner_id=ADMIN_OWNER_ID, file_id=f"file-{number}")
            for number in range(MAX_FILES_OF_A_RECONNECTION + 1)
        ]
        self.assertEqual(
            find_files_to_ask_for(notifiers),
            [f"file-{number}" for number in range(MAX_FILES_OF_A_RECONNECTION)],
        )


# The tests of the imported base class run in its own module.
del GoogleConnectionsTestCase
