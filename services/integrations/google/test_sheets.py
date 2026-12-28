"""Unit tests for the tabs of a spreadsheet."""

from integrations.google.errors import FileRefusedError
from integrations.google.sheets import SheetTab, list_tabs
from integrations.google.test_support import FakeGoogleTestCase

_FILE = "file-id-0123456789"


class TestListTabs(FakeGoogleTestCase):
    def setUp(self) -> None:
        super().setUp()
        account = self.google.add_account("person@example.com")
        self.google.access_tokens["token"] = account
        self.file = account.add_file(_FILE)
        account.picked.add(_FILE)

    def _is_protected(self, *ranges: dict[str, object]) -> bool:
        self.file.sheets = [{
            "properties": {"sheetId": 7, "title": "T", "sheetType": "GRID"},
            "protectedRanges": list(ranges),
        }]
        (tab,) = list_tabs("token", _FILE)
        return tab.is_protected

    def test_order_ids_and_hidden_tabs(self) -> None:
        self.file.sheets = [
            # Google leaves out what is 0 or false.
            {"properties": {"title": "First", "sheetType": "GRID"}},
            {"properties": {"sheetId": 9, "title": "Old", "sheetType": "GRID", "hidden": True}},
        ]
        self.assertEqual(list_tabs("token", _FILE), [
            SheetTab(id=0, title="First", is_hidden=False, is_protected=False),
            SheetTab(id=9, title="Old", is_hidden=True, is_protected=False),
        ])

    def test_tabs_that_hold_no_cells_are_left_out(self) -> None:
        self.file.sheets = [
            {"properties": {"sheetId": 1, "title": "Chart", "sheetType": "OBJECT"}},
            {"properties": {"sheetId": 2, "title": "Data", "sheetType": "DATA_SOURCE"}},
            {"properties": {"sheetId": 3, "title": "Rows", "sheetType": "GRID"}},
        ]
        self.assertEqual([tab.id for tab in list_tabs("token", _FILE)], [3])

    def test_tab_protected_against_this_account(self) -> None:
        whole_tab: dict[str, object] = {"sheetId": 7}
        self.assertTrue(self._is_protected({"range": whole_tab}))
        self.assertTrue(self._is_protected({"range": {**whole_tab, "startRowIndex": 5}}))

    def test_protection_that_does_not_stop_new_rows(self) -> None:
        self.assertFalse(self._is_protected())
        self.assertFalse(self._is_protected({"range": {}, "requestingUserCanEdit": True}))
        self.assertFalse(self._is_protected({"range": {}, "warningOnly": True}))
        self.assertFalse(self._is_protected({"range": {"endRowIndex": 1}}))

    def test_file_out_of_reach(self) -> None:
        with self.assertRaises(FileRefusedError):
            list_tabs("token", "another-file-id")
