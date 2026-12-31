"""Unit tests for the sheets of a spreadsheet."""

from collections.abc import Iterator
from unittest.mock import patch

import httpx

from integrations.google.drive import FILE_NOT_REACHABLE, FILE_VIEW_ONLY, check_spreadsheet
from integrations.google.errors import (
    AccessTokenRefusedError,
    FileRefusedError,
    GoogleClientRefusedError,
    GoogleError,
    GoogleNoAnswerError,
    GoogleNotReachedError,
    GoogleTooManyRequestsError,
    GoogleUnavailableError,
    RowsRefusedError,
)
from integrations.google.http_client import GoogleAnswer
from integrations.google.sheets import (
    SHEET_NOT_FOUND,
    SHEET_PROTECTED,
    FileSheet,
    append_rows,
    check_sheet,
    list_sheets,
)
from integrations.google.test_support import FakeGoogleTestCase, drive_error, sheets_error
from relay_core.user_code_sandbox.reply import Cell

_FILE = "file-id-0123456789"
_SHEET = FileSheet(id=0, title="Sheet1", is_hidden=False, is_protected=False)
_HEADER: dict[str, object] = {"stringValue": "ZZ-HEADER"}


class _SheetTestCase(FakeGoogleTestCase):
    """An account whose access token is ``token``, and the file it picked."""

    def setUp(self) -> None:
        super().setUp()
        self.account = self.google.add_account("person@example.com")
        self.google.access_tokens["token"] = self.account
        self.file = self.account.add_file(_FILE)
        self.account.picked.add(_FILE)


class TestListSheets(_SheetTestCase):
    def _is_protected(self, *ranges: dict[str, object]) -> bool:
        self.file.sheets = [{
            "properties": {"sheetId": 7, "title": "T", "sheetType": "GRID"},
            "protectedRanges": list(ranges),
        }]
        (sheet,) = list_sheets("token", _FILE)
        return sheet.is_protected

    def test_order_ids_and_hidden_sheets(self) -> None:
        self.file.sheets = [
            # Google leaves out what is 0 or false.
            {"properties": {"title": "First", "sheetType": "GRID"}},
            {"properties": {"sheetId": 9, "title": "Old", "sheetType": "GRID", "hidden": True}},
        ]
        self.assertEqual(list_sheets("token", _FILE), [
            FileSheet(id=0, title="First", is_hidden=False, is_protected=False),
            FileSheet(id=9, title="Old", is_hidden=True, is_protected=False),
        ])

    def test_sheets_that_hold_no_cells_are_left_out(self) -> None:
        self.file.sheets = [
            {"properties": {"sheetId": 1, "title": "Chart", "sheetType": "OBJECT"}},
            {"properties": {"sheetId": 2, "title": "Data", "sheetType": "DATA_SOURCE"}},
            {"properties": {"sheetId": 3, "title": "Rows", "sheetType": "GRID"}},
        ]
        self.assertEqual([sheet.id for sheet in list_sheets("token", _FILE)], [3])

    def test_sheet_protected_against_this_account(self) -> None:
        whole_sheet: dict[str, object] = {"sheetId": 7}
        self.assertTrue(self._is_protected({"range": whole_sheet}))
        self.assertTrue(self._is_protected({"range": {**whole_sheet, "startRowIndex": 5}}))

    def test_protection_that_does_not_stop_new_rows(self) -> None:
        self.assertFalse(self._is_protected())
        self.assertFalse(self._is_protected({"range": {}, "requestingUserCanEdit": True}))
        self.assertFalse(self._is_protected({"range": {}, "warningOnly": True}))
        self.assertFalse(self._is_protected({"range": {"endRowIndex": 1}}))

    def test_file_out_of_reach(self) -> None:
        with self.assertRaises(FileRefusedError):
            list_sheets("token", "another-file-id")


class TestCheckSheet(_SheetTestCase):
    def test_returns_the_sheet(self) -> None:
        self.assertEqual(check_sheet("token", _FILE, 0).title, "Sheet1")

    def test_refused_sheets(self) -> None:
        self.file.sheets = [
            {"properties": {"sheetId": 1, "title": "Chart", "sheetType": "OBJECT"}},
            {"properties": {"sheetId": 2, "title": "P", "sheetType": "GRID"},
             "protectedRanges": [{"range": {}}]},
        ]
        for sheet_id, message in ((0, SHEET_NOT_FOUND), (1, SHEET_NOT_FOUND), (2, SHEET_PROTECTED)):
            with self.subTest(sheet_id=sheet_id), self.assertRaises(FileRefusedError) as ctx:
                check_sheet("token", _FILE, sheet_id)
            self.assertEqual(ctx.exception.user_message, message)


class TestAppendRows(_SheetTestCase):
    def _error_of_append(self) -> GoogleError:
        with self.assertRaises(GoogleError) as ctx:
            append_rows("token", _FILE, _SHEET, [["x"]])
        self.assertNotIn("quote", str(ctx.exception))
        self.assertNotIn(_FILE, str(ctx.exception))
        self.assertNotIn("Sheet1", str(ctx.exception))
        return ctx.exception

    def test_every_kind_of_cell(self) -> None:
        append_rows("token", _FILE, _SHEET, [
            ["AAPL", 1.5, True, False, None, "", 0.0], ["second row"], [None, "no first cell"],
        ])
        self.assertEqual(self.file.rows[0], [
            [
                {"stringValue": "AAPL"}, {"numberValue": 1.5}, {"boolValue": True},
                {"boolValue": False}, {}, {}, {"numberValue": 0.0},
            ],
            [{"stringValue": "second row"}],
            [{}, {"stringValue": "no first cell"}],
        ])
        self.assertEqual(self.google.calls["append"], 1)

    def test_rows_without_a_first_cell_stay_below_the_header(self) -> None:
        """Where the first column was never used, the other request begins at the top."""
        for first_cell in (None, ""):
            with self.subTest(first_cell=first_cell):
                self.file.rows[0] = [[{}, _HEADER]]
                append_rows("token", _FILE, _SHEET, [[first_cell, 123.0, True], [first_cell, "=1"]])
                self.assertEqual([row[1] for row in self.file.rows[0]], [
                    _HEADER, {"numberValue": 123.0}, {"stringValue": "=1"},
                ])

    def test_rows_are_inserted_from_the_first_column(self) -> None:
        """With the request that a formula filling a column, or dropdowns, do not lead astray."""
        cases: list[list[list[Cell]]] = [[["x"]], [[None, 1.0], ["x"]], [[0.0]], [[False]]]
        for rows in cases:
            with self.subTest(rows=rows), \
                 patch("integrations.google.sheets.send_to_google") as send:
                send.return_value = GoogleAnswer(200, b"{}")
                append_rows("token", _FILE, _SHEET, rows)
                self.assertTrue(send.call_args.args[1].endswith("/values/%27Sheet1%27%21A%3AA:append"))
                self.assertEqual(send.call_args.kwargs["params"], {
                    "valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS",
                })

    def test_text_is_never_a_formula(self) -> None:
        texts = ["=1+1", "+1", "-1", "@A1", "'=1", "=IMPORTXML(\"x\")", "12", "TRUE", "é" * 1000]
        cells = [{"stringValue": text} for text in texts]
        append_rows("token", _FILE, _SHEET, [texts])
        append_rows("token", _FILE, _SHEET, [[None, *texts]])
        self.assertEqual(self.file.rows[0], [cells, [{}, *cells]])

    def test_iso_dates_become_dates_with_both_requests(self) -> None:
        append_rows("token", _FILE, _SHEET, [["2026-12-30T12:00:00", "2026-12-30", "AAPL 1"]])
        append_rows("token", _FILE, _SHEET, [[None, "2026-12-30T12:00:00"]])
        self.assertEqual(self.file.rows[0], [
            [{"numberValue": 46386.5}, {"numberValue": 46386.0}, {"stringValue": "AAPL 1"}],
            [{}, {"numberValue": 46386.5}],
        ])

    def test_time_google_gets_to_add_rows(self) -> None:
        for arguments, expected in (({}, 60.0), ({"deadline_s": 7.0}, 7.0)):
            with self.subTest(expected=expected), \
                 patch("integrations.google.sheets.send_to_google") as send:
                send.return_value = GoogleAnswer(200, b"{}")
                append_rows("token", _FILE, _SHEET, [["x"]], **arguments)
                self.assertEqual(send.call_args.kwargs["deadline_s"], expected)

    def test_rows_go_to_the_chosen_sheet(self) -> None:
        titles = ["T", "Bob's trades", "'quoted'", "a/b?c=d&e#f%20", "Été 2026!A1:B2", "A1", "📈"]
        self.file.sheets += [
            {"properties": {"sheetId": number, "title": title, "sheetType": "GRID"}}
            for number, title in enumerate(titles, start=1)
        ]
        rows_of_both_requests: list[list[Cell]] = [["x"], [None, "x"]]
        for number, title in enumerate(titles, start=1):
            for row in rows_of_both_requests:
                with self.subTest(title=title, row=row):
                    self.file.rows.clear()
                    append_rows("token", _FILE, check_sheet("token", _FILE, number), [row])
                    self.assertEqual({key: len(rows) for key, rows in self.file.rows.items()},
                                     {number: 1})

    def test_sheet_renamed_since_the_check_gets_no_rows(self) -> None:
        self.file.sheets = [
            {"properties": {"sheetId": 0, "title": "ZZ-NEW-NAME", "sheetType": "GRID"}},
        ]
        self.assertIsInstance(self._error_of_append(), RowsRefusedError)
        self.assertEqual(self.file.rows, {})

    def test_file_in_the_bin_takes_rows_and_only_the_file_check_refuses_it(self) -> None:
        self.file.trashed = True
        append_rows("token", _FILE, _SHEET, [["x"]])
        self.assertEqual(len(self.file.rows[0]), 1)
        with self.assertRaises(FileRefusedError):
            check_spreadsheet("token", _FILE)

    def test_deleted_and_protected_sheets(self) -> None:
        self.file.sheets = [{"properties": {"sheetId": 7, "title": "T", "sheetType": "GRID"}}]
        self.assertIsInstance(self._error_of_append(), RowsRefusedError)
        self.file.sheets = [{
            "properties": {"sheetId": 0, "title": "Sheet1", "sheetType": "GRID"},
            "protectedRanges": [{"range": {}}],
        }]
        self.assertIsInstance(self._error_of_append(), RowsRefusedError)
        self.assertEqual(self.file.rows, {})

    def test_fake_takes_no_rows_for_a_sheet_that_check_sheet_refuses_as_not_a_grid(self) -> None:
        self.file.sheets = [{"properties": {"sheetId": 0, "title": "Sheet1", "sheetType": "OBJECT"}}]
        with self.assertRaises(FileRefusedError):
            check_sheet("token", _FILE, 0)
        self.assertIsInstance(self._error_of_append(), RowsRefusedError)
        self.assertEqual(self.file.rows, {})

    def test_no_rows_sends_nothing(self) -> None:
        append_rows("token", _FILE, _SHEET, [])
        self.assertEqual(self.google.calls["append"], 0)
        self.assertEqual(self.file.rows, {})
        # The file id is still checked.
        with self.assertRaises(FileRefusedError):
            append_rows("token", "short", _SHEET, [])

    def test_file_that_cannot_be_written(self) -> None:
        self.file.can_edit = False
        error = self._error_of_append()
        self.assertIsInstance(error, FileRefusedError)
        self.assertEqual(getattr(error, "user_message", None), FILE_VIEW_ONLY)
        self.account.picked.clear()
        error = self._error_of_append()
        self.assertEqual(getattr(error, "user_message", None), FILE_NOT_REACHABLE)

    def test_what_each_refusal_means(self) -> None:
        cases: list[tuple[httpx.Response, type[GoogleError]]] = [
            (sheets_error(401, "UNAUTHENTICATED"), AccessTokenRefusedError),
            (sheets_error(429, "RESOURCE_EXHAUSTED"), GoogleTooManyRequestsError),
            # A quota error that is a 403 is temporary, not a lack of access.
            (drive_error(403, "rateLimitExceeded"), GoogleTooManyRequestsError),
            (drive_error(403, "accessNotConfigured"), GoogleClientRefusedError),
            (sheets_error(500, "INTERNAL"), GoogleUnavailableError),
            (httpx.Response(302), GoogleUnavailableError),
            # These can come from a server in front of the one that adds rows:
            # the rows may be there.
            (httpx.Response(502, content=b"<html>"), GoogleNoAnswerError),
            (sheets_error(503, "UNAVAILABLE"), GoogleNoAnswerError),
            (sheets_error(504, "DEADLINE_EXCEEDED"), GoogleNoAnswerError),
        ]
        for response, expected in cases:
            self.google.answer("append", response)
            with self.subTest(status=response.status_code):
                self.assertIs(type(self._error_of_append()), expected)

    def test_request_that_did_not_leave_and_answer_that_is_lost(self) -> None:
        self.google.answer("append", httpx.ConnectError("refused"))
        self.assertIsInstance(self._error_of_append(), GoogleNotReachedError)
        self.assertEqual(self.file.rows, {})

        def lose_answer() -> None:
            raise httpx.ReadTimeout("no answer")

        self.google.before.clear()
        self.google.after["append"] = lose_answer
        self.assertIsInstance(self._error_of_append(), GoogleNoAnswerError)
        # What makes a send without an answer different: the row is there.
        self.assertEqual(len(self.file.rows[0]), 1)

    def test_answer_that_breaks_off_counts_by_its_status(self) -> None:
        def break_off(status: int) -> httpx.Response:
            return httpx.Response(status, stream=_BrokenBody())

        self.google.after["append"] = lambda: break_off(200)
        append_rows("token", _FILE, _SHEET, [["x"]])
        cases: list[tuple[int, type[GoogleError]]] = [
            (401, AccessTokenRefusedError), (403, GoogleUnavailableError),
            (500, GoogleUnavailableError), (502, GoogleNoAnswerError),
            (503, GoogleNoAnswerError), (504, GoogleNoAnswerError),
        ]
        self.google.after.clear()
        for status, expected in cases:
            def before(status: int = status) -> httpx.Response:
                return break_off(status)

            self.google.before["append"] = before
            with self.subTest(status=status):
                self.assertIs(type(self._error_of_append()), expected)

    def test_file_id_that_is_not_one_is_never_put_in_an_address(self) -> None:
        for file_id in ("", "short", "../../drive/v3/files", f"{_FILE}?x=1", f"{_FILE}\n"):
            with self.subTest(file_id=file_id), self.assertRaises(FileRefusedError):
                append_rows("token", file_id, _SHEET, [["x"]])
        self.assertEqual(self.google.calls["append"], 0)


class _BrokenBody(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b"{"
        raise httpx.ReadError("connection lost")
