"""Unit tests for a stored Google Sheet notifier and its settings."""

import dataclasses
import json
import unittest
from typing import Any

from pydantic import ValidationError

from relay_core.console_db.notifiers import StoreCorruptError
from relay_core.notifier.google_sheet.notifier import GoogleSheetNotifier
from relay_core.notifier.google_sheet.settings import GoogleSheetChoice
from relay_core.notifier.google_sheet.test_support import CODE, FILE_NAME, make_record
from relay_core.notifier.records import build_notifier, record_from_row, row_from_record
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.limits import MAX_CODE_BYTES

_OWNER = OwnerId("a" * 32)


class TestStoredRecord(unittest.TestCase):
    def test_roundtrip(self) -> None:
        record = make_record(owner_id=_OWNER, relays=[RelayId("ibkr")], enabled=False)
        self.assertEqual(record_from_row(row_from_record(record)), record)

    def test_builds_a_notifier_of_the_same_owner(self) -> None:
        notifier = build_notifier(make_record(owner_id=_OWNER, keep_unsent_days=0))
        if not isinstance(notifier, GoogleSheetNotifier):
            raise AssertionError(type(notifier))
        self.assertEqual(
            (notifier.owner_id, notifier.instance_label, notifier.keep_unsent_days),
            (_OWNER, "s1", 0),
        )

    def test_invalid_stored_settings_are_corrupt_and_not_quoted(self) -> None:
        row = row_from_record(make_record(owner_id=_OWNER))
        settings = json.loads(row.settings_json)
        for broken in ({**settings, "sheetId": "ZZ"}, {**settings, "more": 1}, {}):
            with self.assertRaises(StoreCorruptError) as raised:
                record_from_row(dataclasses.replace(row, settings_json=json.dumps(broken)))
            self.assertNotIn("ZZ", str(raised.exception))
            self.assertIsNone(raised.exception.__cause__)


class TestChoice(unittest.TestCase):
    def _parse(self, **changes: Any) -> GoogleSheetChoice:
        return GoogleSheetChoice.model_validate({
            "connectionId": "c", "fileId": "f", "sheetId": 0, "sandboxCode": CODE,
            "keepUnsentDays": 7, "saveLastCodeError": True, **changes,
        })

    def test_refused_values(self) -> None:
        for changes in (
            {"connectionId": ""}, {"connectionId": "x" * 65}, {"fileId": ""},
            {"fileId": "x" * 201}, {"sheetId": -1}, {"sheetId": 2**31}, {"sheetId": True},
            {"sheetId": "0"}, {"sandboxCode": " \n"}, {"sandboxCode": "x" * (MAX_CODE_BYTES + 1)},
            {"sandboxCode": "é" * (MAX_CODE_BYTES // 2 + 1)},
            {"keepUnsentDays": -1}, {"keepUnsentDays": 31}, {"keepUnsentDays": 1.5},
            {"saveLastCodeError": None}, {"saveLastCodeError": 1}, {"saveLastCodeError": "yes"},
            # Only Google names a file.
            {"fileName": FILE_NAME},
        ):
            with self.subTest(changes=str(changes)[:60]), \
                 self.assertRaises(ValidationError):
                self._parse(**changes)

    def test_limits_themselves_are_accepted(self) -> None:
        self._parse(sandboxCode="x" * MAX_CODE_BYTES, keepUnsentDays=30, sheetId=2**31 - 1)
        self._parse(keepUnsentDays=0)

    def test_error_does_not_quote_the_code(self) -> None:
        with self.assertRaises(ValidationError) as raised:
            self._parse(sandboxCode="ZZ" * MAX_CODE_BYTES)
        self.assertNotIn("ZZ", str(raised.exception))

    def test_repr_holds_neither_the_code_nor_the_file(self) -> None:
        shown = repr(make_record(owner_id=_OWNER))
        for private in ("ZZ-CODE", FILE_NAME, "file-id-0123456789"):
            self.assertNotIn(private, shown)
