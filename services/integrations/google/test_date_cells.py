"""Unit tests for the dates in the cells of a sheet."""

import unittest

from integrations.google.date_cells import convert_iso_date
from relay_core.user_code_sandbox.reply import Cell


class TestConvertIsoDate(unittest.TestCase):
    def test_dates_become_days_since_day_zero(self) -> None:
        cases: dict[str, float] = {
            # The examples of Google's reference.
            "1900-01-01T12:00:00": 2.5,
            "1900-02-01T15:00:00": 33.625,
            # The first was seen as a date in a real sheet.
            "2026-12-30T14:24:53": 46386 + (14 * 3600 + 24 * 60 + 53) / 86400,
            "2026-12-30": 46386.0,
            "2024-02-29T00:00:00": 45351.0,
        }
        for text, expected in cases.items():
            with self.subTest(text):
                converted = convert_iso_date(text)
                self.assertIsInstance(converted, float)
                self.assertAlmostEqual(float(converted or 0), expected, places=9)

    def test_an_offset_is_brought_to_utc(self) -> None:
        for text in (
            "2026-12-30T12:00:00Z", "2026-12-30T12:00:00.000Z", "2026-12-30T12:00:00+00:00",
            "2026-12-30T17:30:00+05:30", "2026-12-30T07:00:00-05:00",
        ):
            with self.subTest(text):
                self.assertEqual(convert_iso_date(text), 46386.5)

    def test_everything_else_stays_as_it_is(self) -> None:
        cells: list[Cell] = [
            None, True, False, 0.0, 46386.6, "", "AAPL", "7", "2026", "2026-12", "20261230",
            "12/30/2026", "AAPL 1", "AAPL 2026-12-30", "2026-12-30 ", "2026-12-30\n",
            "2026-12-30T14:24", "2026-12-30T", "=2026-12-30", "'2026-12-30",
            # The way to keep a timestamp as text.
            "2026-12-30 14:24:53",
            # Digits of another script.
            "٢٠٢٦-١٢-٣٠",
            # Shaped like a date, and not one.
            "2026-02-30", "2026-13-01", "0000-01-01", "2026-12-30T24:00:00",
            "2026-12-30T14:60:00", "2026-12-30T14:24:53+99:00",
            # Out of Python's range once it is in UTC, and before Google's day zero.
            "9999-12-31T23:59:59-23:00", "0001-01-01T00:00:00+23:00", "1899-12-29",
        ]
        for cell in cells:
            with self.subTest(cell=cell):
                self.assertIs(convert_iso_date(cell), cell)
