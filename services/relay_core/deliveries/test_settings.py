"""Unit tests for the deliveries db env getters."""

import os
import unittest
from unittest.mock import patch

from relay_core.deliveries.settings import (
    DEFAULT_DELIVERIES_DB_PATH,
    DEFAULT_RETRY_DELAYS_S,
    get_deliveries_db_path,
    get_delivery_retention_days,
    get_delivery_retry_delays_s,
)


class TestDeliveriesDbPath(unittest.TestCase):
    def test_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_deliveries_db_path(), DEFAULT_DELIVERIES_DB_PATH)

    def test_override(self) -> None:
        with patch.dict(os.environ, {"DELIVERIES_DB_PATH": " /tmp/x.db "}, clear=True):
            self.assertEqual(get_deliveries_db_path(), "/tmp/x.db")


class TestRetentionDays(unittest.TestCase):
    def test_default_is_30(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_delivery_retention_days(), 30)

    def test_override(self) -> None:
        with patch.dict(os.environ, {"DELIVERY_RETENTION_DAYS": "7"}, clear=True):
            self.assertEqual(get_delivery_retention_days(), 7)

    def test_rejects_zero_and_garbage(self) -> None:
        for raw in ("0", "-1", "soon"):
            with self.subTest(raw=raw), \
                 patch.dict(os.environ, {"DELIVERY_RETENTION_DAYS": raw}, clear=True), \
                 self.assertRaisesRegex(SystemExit, "DELIVERY_RETENTION_DAYS"):
                get_delivery_retention_days()


class TestRetryDelays(unittest.TestCase):
    def test_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_delivery_retry_delays_s(), DEFAULT_RETRY_DELAYS_S)
        self.assertEqual(DEFAULT_RETRY_DELAYS_S, (60, 300, 900, 3600, 21600))

    def test_override(self) -> None:
        with patch.dict(os.environ, {"DELIVERY_RETRY_DELAYS_S": "10, 20"}, clear=True):
            self.assertEqual(get_delivery_retry_delays_s(), (10, 20))

    def test_none_disables_retries(self) -> None:
        with patch.dict(os.environ, {"DELIVERY_RETRY_DELAYS_S": "None"}, clear=True):
            self.assertEqual(get_delivery_retry_delays_s(), ())

    def test_rejects_invalid_values(self) -> None:
        too_many = ",".join(["60"] * 21)
        for raw in ("abc", "60,,300", "60,0", "-5", "1.5", too_many):
            with self.subTest(raw=raw), \
                 patch.dict(os.environ, {"DELIVERY_RETRY_DELAYS_S": raw}, clear=True), \
                 self.assertRaisesRegex(SystemExit, "DELIVERY_RETRY_DELAYS_S"):
                get_delivery_retry_delays_s()
