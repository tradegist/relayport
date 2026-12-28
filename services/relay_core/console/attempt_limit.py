"""A limit on how often someone may do something."""

import math
from collections import deque

# Upper bound on what is tracked, so a flood of distinct keys (such as the
# addresses of clients) cannot grow a limit without end.
_MAX_TRACKED_KEYS = 4096


class AttemptLimit:
    """At most *max_attempts* in any *window_s* seconds, for each key.

    A key is whatever the limit applies to: a client address, an owner id.

    In-memory, so a relay restart clears it. Only ever touched from the
    event-loop thread, and ``register_attempt`` checks and records in one
    call with no ``await`` in between: concurrent requests cannot all slip
    past the limit before any of them is counted.
    """

    def __init__(self, max_attempts: int, window_s: float) -> None:
        self._max_attempts = max_attempts
        self._window_s = window_s
        self._attempts: dict[str, deque[float]] = {}

    def _prune(self, key: str, now: float) -> deque[float]:
        attempts = self._attempts.get(key)
        if attempts is None:
            return deque()
        while attempts and attempts[0] <= now - self._window_s:
            attempts.popleft()
        if not attempts:
            del self._attempts[key]
        return attempts

    def _prune_all(self, now: float) -> None:
        for key in list(self._attempts):
            self._prune(key, now)

    def register_attempt(self, key: str, now: float) -> int:
        """Count one attempt.

        Returns 0 when it may proceed, otherwise the number of seconds to
        wait. An attempt that is refused is not counted.
        """
        attempts = self._prune(key, now)
        if len(attempts) >= self._max_attempts:
            return max(1, math.ceil(attempts[0] + self._window_s - now))
        if not attempts:
            if len(self._attempts) >= _MAX_TRACKED_KEYS:
                self._prune_all(now)
            if len(self._attempts) >= _MAX_TRACKED_KEYS:
                # Fail closed: refuse what cannot be tracked.
                return math.ceil(self._window_s)
            attempts = self._attempts.setdefault(key, deque())
        attempts.append(now)
        return 0

    def reset(self, key: str) -> None:
        """Forget the attempts of *key*, such as after a successful login."""
        self._attempts.pop(key, None)
