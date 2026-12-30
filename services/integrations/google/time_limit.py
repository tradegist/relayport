"""The time an operation of several requests may take in all."""

import time

from .errors import GoogleUnavailableError
from .http_client import DEADLINE_S


class TimeLimit:
    """Counts down from *limit_s*. With None each step has its own limit only."""

    def __init__(self, limit_s: float | None) -> None:
        self._ends_at = None if limit_s is None else time.monotonic() + limit_s

    def left_s(self) -> float | None:
        """What is left. None without a limit.

        Raises:
            GoogleUnavailableError: When nothing is.
        """
        if self._ends_at is None:
            return None
        left_s = self._ends_at - time.monotonic()
        if left_s <= 0:
            raise GoogleUnavailableError("no time was left for the next request")
        return left_s

    def request_deadline_s(self, longest_s: float = DEADLINE_S) -> float:
        """How long the next request may take. Raises as ``left_s``."""
        left_s = self.left_s()
        return longest_s if left_s is None else min(longest_s, left_s)
