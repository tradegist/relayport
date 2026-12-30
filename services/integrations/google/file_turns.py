"""One write at a time to a Google Sheet, across every user and notifier.

Google advises one request per second for a spreadsheet, and rows that two
requests add at the same time can end up in any order. Several threads write,
and two users can choose the same file.
"""

import threading
import time
from collections.abc import Callable

# Between the end of a write and the start of the next one to the same file.
MIN_GAP_S = 1.0


class FileTurnNotTakenError(Exception):
    """The file was in use for as long as the caller could wait."""


class FileTurns:
    """Turns named by the id of a file. In memory: one process writes.

    A file is known only while its turn is held, and for ``MIN_GAP_S`` after
    a write.
    """

    def __init__(self, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic
        # Guards the two below, and wakes who waits when a turn is given back.
        self._changed = threading.Condition()
        self._held_file_ids: set[str] = set()
        self._last_write_ends: dict[str, float] = {}

    def take(self, file_id: str, *, wait_limit_s: float) -> None:
        """Take the turn of a file. Whoever has it must call ``give_back``.

        Raises:
            FileTurnNotTakenError: When it does not come within *wait_limit_s*.
        """
        ends_at = self._monotonic() + wait_limit_s
        with self._changed:
            while True:
                now = self._monotonic()
                self._forget_old_writes(now)
                last_write_end = self._last_write_ends.get(file_id)
                is_held = file_id in self._held_file_ids
                if not is_held and last_write_end is None:
                    self._held_file_ids.add(file_id)
                    return
                left_s = ends_at - now
                if left_s <= 0:
                    raise FileTurnNotTakenError
                gap_s = (
                    left_s if is_held or last_write_end is None
                    else last_write_end + MIN_GAP_S - now
                )
                self._changed.wait(min(left_s, gap_s))

    def give_back(self, file_id: str, *, has_written: bool) -> None:
        """End a turn. *has_written*: a write was sent, whatever became of it."""
        with self._changed:
            self._held_file_ids.discard(file_id)
            if has_written:
                self._last_write_ends[file_id] = self._monotonic()
            self._changed.notify_all()

    def _forget_old_writes(self, now: float) -> None:
        self._last_write_ends = {
            file_id: ended_at for file_id, ended_at in self._last_write_ends.items()
            if now - ended_at < MIN_GAP_S
        }
