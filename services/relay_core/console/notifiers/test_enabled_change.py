"""Unit tests for turning a notifier on or off, for both types."""

import dataclasses
import unittest

from relay_core.console.notifiers.enabled_change import EnabledState, change_enabled
from relay_core.console_db.notifiers import RelayPortPause
from relay_core.console_db.test_support import ADMIN_OWNER_ID
from relay_core.notifier.base_record import BaseNotifierRecord
from relay_core.notifier.google_sheet.test_support import make_record

_THEN = "2027-01-01T00:00:00Z"
_NOW = "2027-01-08T00:00:00Z"
_PAUSE = RelayPortPause(paused_at="2027-01-07T14:20:00Z", after_days=7)


def _record(*, enabled: bool, pause: RelayPortPause | None = None) -> BaseNotifierRecord:
    return dataclasses.replace(
        make_record("n1", owner_id=ADMIN_OWNER_ID, enabled=enabled),
        turned_on_at=_THEN, relayport_pause=pause,
    )


class TestChangeEnabled(unittest.TestCase):
    def test_what_a_patch_makes_of_it(self) -> None:
        on, off = _record(enabled=True), _record(enabled=False)
        paused = _record(enabled=False, pause=_PAUSE)
        cases: tuple[tuple[BaseNotifierRecord, bool | None, EnabledState], ...] = (
            (on, None, EnabledState(True, _THEN, None)),
            (on, True, EnabledState(True, _THEN, None)),
            (on, False, EnabledState(False, _THEN, None)),
            (off, None, EnabledState(False, _THEN, None)),
            (off, True, EnabledState(True, _NOW, None)),
            (paused, None, EnabledState(False, _THEN, _PAUSE)),
            (paused, False, EnabledState(False, _THEN, _PAUSE)),
            (paused, True, EnabledState(True, _NOW, None)),
        )
        for record, enabled, expected in cases:
            with self.subTest(expected=expected, patch=enabled):
                self.assertEqual(change_enabled(record, enabled, now=_NOW), expected)


if __name__ == "__main__":
    unittest.main()
