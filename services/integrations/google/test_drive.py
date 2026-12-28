"""Unit tests for the account and the check of a picked file."""

import httpx

from integrations.google.drive import check_spreadsheet, get_account
from integrations.google.errors import (
    AccessTokenRefusedError,
    FileRefusedError,
    GoogleUnavailableError,
)
from integrations.google.test_support import FakeGoogleTestCase, drive_error

_FILE = "file-id-0123456789"


class DriveTestCase(FakeGoogleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.account = self.google.add_account("person@example.com", "permission-7")
        self.google.access_tokens["token"] = self.account
        self.file = self.account.add_file(_FILE)
        self.account.picked.add(_FILE)


class TestGetAccount(DriveTestCase):
    def test_id_is_the_permanent_one_not_the_email(self) -> None:
        account = get_account("token")
        self.assertEqual((account.id, account.email), ("permission-7", "person@example.com"))
        self.assertNotIn("person", repr(account))

    def test_refused_token(self) -> None:
        with self.assertRaises(AccessTokenRefusedError):
            get_account("other")

    def test_unexpected_refusal_is_unavailable(self) -> None:
        self.google.answer("about", drive_error(404, "notFound"))
        with self.assertRaises(GoogleUnavailableError):
            get_account("token")


class TestCheckSpreadsheet(DriveTestCase):
    def _refusal(self, file_id: str = _FILE) -> str:
        with self.assertRaises(FileRefusedError) as ctx:
            check_spreadsheet("token", file_id)
        self.assertNotIn(file_id, ctx.exception.user_message)
        return ctx.exception.user_message

    def test_spreadsheet_that_can_be_written_to(self) -> None:
        spreadsheet = check_spreadsheet("token", _FILE)
        self.assertEqual((spreadsheet.id, spreadsheet.name), (_FILE, "Trades 2026"))
        self.assertNotIn("Trades", repr(spreadsheet))

    def test_another_kind_of_file(self) -> None:
        self.file.mime_type = "application/vnd.google-apps.document"
        self.assertIn("not a Google Sheet", self._refusal())

    def test_file_in_the_bin(self) -> None:
        self.file.trashed = True
        self.assertIn("in the bin", self._refusal())

    def test_read_only_file(self) -> None:
        self.file.can_edit = False
        self.assertIn("only view", self._refusal())

    def test_file_with_locked_content(self) -> None:
        self.file.can_modify_content = False
        self.assertIn("only view", self._refusal())

    def test_file_that_was_never_picked(self) -> None:
        self.account.picked.clear()
        self.assertIn("not chosen", self._refusal())

    def test_file_that_is_gone(self) -> None:
        self.account.files.clear()
        self.assertIn("it is gone", self._refusal())

    def test_id_that_would_change_the_address_is_never_sent(self) -> None:
        for file_id in ("../about?x=1234567", "a/b/c/d/e/f/g/h", "x" * 201, "short", f"{_FILE}\n"):
            with self.subTest(file_id=file_id):
                self._refusal(file_id)
        self.assertEqual(self.google.calls["file"], 0)

    def test_capabilities_that_are_missing_count_as_refused(self) -> None:
        self.google.answer("file", httpx.Response(200, json={
            "id": _FILE, "name": "n", "mimeType": self.file.mime_type, "trashed": False,
            "capabilities": {},
        }))
        self.assertIn("only view", self._refusal())

    def test_shared_drives_are_included(self) -> None:
        requests: list[httpx.Request] = []
        handle = self.google.handle

        def record(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return handle(request)

        self.google.handle = record  # type: ignore[method-assign]  # wraps the fake's own handler
        check_spreadsheet("token", _FILE)
        self.assertEqual(requests[0].url.params["supportsAllDrives"], "true")

    def test_google_down(self) -> None:
        self.google.answer("file", httpx.Response(503))
        with self.assertRaises(GoogleUnavailableError):
            check_spreadsheet("token", _FILE)
