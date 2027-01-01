"""Unit tests for the stored names of a notifier's file and sheet."""

import os
from unittest.mock import patch

from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers
from relay_core.console_db.test_support import ADMIN_ID, USER_ID, insert_user
from relay_core.deliveries.trade_queue.test_support import OTHER_OWNER, OWNER, QueueTestCase
from relay_core.notifier.google_sheet.record import (
    GoogleSheetRecord,
    google_sheet_record_from_row,
    to_sheet_target,
)
from relay_core.notifier.google_sheet.settings import GoogleSheetSettings
from relay_core.notifier.google_sheet.sheet_access import CheckedSheet, SheetTarget
from relay_core.notifier.google_sheet.stored_names import store_names_given_by_google
from relay_core.notifier.google_sheet.test_support import FILE_NAME, SHEET_NAME, make_record
from relay_core.notifier.records import row_from_record
from relay_core.owner_id import OwnerId

_NEW_NAMES = CheckedSheet(file_name="ZZ-NEW-FILE-NAME", sheet_name="ZZ-NEW-SHEET-NAME")


class TestStoredNames(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.record = make_record(owner_id=OWNER)
        self.target = to_sheet_target(self.record.settings)
        with connect() as conn:
            insert_user(conn, ADMIN_ID, sign_in_name="admin", is_admin=True)
            insert_user(conn, USER_ID)
            OwnedNotifiers(conn, OWNER).insert_notifier(row_from_record(self.record))
            # Another user's notifier, of the same sheet.
            OwnedNotifiers(conn, OTHER_OWNER).insert_notifier(
                row_from_record(make_record("s2", owner_id=OTHER_OWNER)),
            )

    def _row(self, owner_id: OwnerId = OWNER, notifier_id: str = "s1") -> NotifierRow:
        with connect() as conn:
            row = OwnedNotifiers(conn, owner_id).get_notifier(notifier_id)
        if row is None:
            raise AssertionError("The notifier is gone")
        return row

    def _stored(self, owner_id: OwnerId = OWNER, notifier_id: str = "s1") -> GoogleSheetRecord:
        return google_sheet_record_from_row(self._row(owner_id, notifier_id))

    def _names(self, owner_id: OwnerId = OWNER, notifier_id: str = "s1") -> tuple[str, str]:
        settings = self._stored(owner_id, notifier_id).settings
        return settings.fileName, settings.sheetName

    def test_new_names_are_stored_and_nothing_else_changes(self) -> None:
        store_names_given_by_google(OWNER, "s1", self.target, _NEW_NAMES)
        stored = self._stored()
        self.assertEqual(self._names(), ("ZZ-NEW-FILE-NAME", "ZZ-NEW-SHEET-NAME"))
        self.assertEqual(stored.settings, self.record.settings.model_copy(update={
            "fileName": "ZZ-NEW-FILE-NAME", "sheetName": "ZZ-NEW-SHEET-NAME",
        }))
        self.assertEqual(
            (stored.name, stored.enabled, stored.relays, stored.updated_at),
            (self.record.name, self.record.enabled, self.record.relays, self.record.updated_at),
        )

    def test_one_new_name_is_enough(self) -> None:
        only_the_sheet = CheckedSheet(file_name=FILE_NAME, sheet_name="ZZ-NEW-SHEET-NAME")
        store_names_given_by_google(OWNER, "s1", self.target, only_the_sheet)
        self.assertEqual(self._names(), (FILE_NAME, "ZZ-NEW-SHEET-NAME"))

    def test_another_owners_notifier_keeps_its_names(self) -> None:
        store_names_given_by_google(OWNER, "s2", self.target, _NEW_NAMES)
        self.assertEqual(self._names(OTHER_OWNER, "s2"), (FILE_NAME, SHEET_NAME))

    def test_names_of_a_sheet_the_notifier_no_longer_writes_to_are_not_stored(self) -> None:
        target = self.target
        others = (
            SheetTarget("another-connection", target.file_id, target.sheet_id),
            SheetTarget(target.connection_id, "another-file-0123456789", target.sheet_id),
            SheetTarget(target.connection_id, target.file_id, target.sheet_id + 1),
        )
        for other in others:
            store_names_given_by_google(OWNER, "s1", other, _NEW_NAMES)
        self.assertEqual(self._names(), (FILE_NAME, SHEET_NAME))

    def test_unchanged_names_write_nothing(self) -> None:
        with patch.object(OwnedNotifiers, "update_notifier") as update_notifier:
            store_names_given_by_google(
                OWNER, "s1", self.target, CheckedSheet(file_name=FILE_NAME, sheet_name=SHEET_NAME),
            )
        update_notifier.assert_not_called()
        self.assertEqual(self.log_lines, [])

    def test_notifier_that_is_gone_or_of_another_type_is_left_alone(self) -> None:
        store_names_given_by_google(OWNER, "nowhere", self.target, _NEW_NAMES)
        with connect() as conn:
            conn.execute("UPDATE notifiers SET type = 'webhook' WHERE owner_id = ?", (OWNER,))
            conn.commit()
        store_names_given_by_google(OWNER, "s1", self.target, _NEW_NAMES)
        settings = GoogleSheetSettings.model_validate_json(self._row().settings_json)
        self.assertEqual((settings.fileName, settings.sheetName), (FILE_NAME, SHEET_NAME))

    def test_failure_is_logged_without_a_name_and_never_raised(self) -> None:
        with connect() as conn:
            row = OwnedNotifiers(conn, OWNER).get_notifier("s1")
            if row is None:
                raise AssertionError("The notifier is gone")
            broken = NotifierRow(
                id=row.id, owner_id=row.owner_id, type=row.type, name=row.name,
                enabled=row.enabled, relays=row.relays,
                settings_json='{"fileName": "ZZ-FILE-NAME"}', secrets_json=row.secrets_json,
                created_at=row.created_at, updated_at=row.updated_at,
                turned_on_at=row.turned_on_at, relayport_pause=row.relayport_pause,
            )
            OwnedNotifiers(conn, OWNER).update_notifier(broken)
        store_names_given_by_google(OWNER, "s1", self.target, _NEW_NAMES)
        with connect() as conn:
            conn.execute(
                "UPDATE notifiers SET settings = 'ZZ-DAMAGED' WHERE owner_id = ?", (OWNER,),
            )
            conn.commit()
        store_names_given_by_google(OWNER, "s1", self.target, _NEW_NAMES)
        blocker = self.tmp_dir / "not-a-directory"
        blocker.write_text("")
        with patch.dict(os.environ, {"CONSOLE_DB_PATH": str(blocker / "console.sqlite")}):
            store_names_given_by_google(OWNER, "s1", self.target, _NEW_NAMES)
        self.assertEqual(len(self.log_lines), 3)
        for line in self.log_lines:
            self.assertIn("could not be stored", line)
            for private in ("ZZ-", "not-a-directory"):
                self.assertNotIn(private, line)
