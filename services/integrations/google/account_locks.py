"""One operation at a time on a Google account, across every owner.

Refreshing a token, storing the one of a new sign-in and disconnecting all
take the lock of the account. Revoking a grant ends the tokens of every
user who connected the same account, so a lock per connection is not enough.
"""

import contextlib
import threading
from collections.abc import Iterator

from .errors import GoogleUnavailableError


class AccountLocks:
    """Locks named by the keyed hash of a Google account id.

    A lock exists only while someone holds it or waits for it.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        # The lock, and how many threads hold it or wait for it.
        self._locks: dict[str, tuple[threading.Lock, int]] = {}

    @contextlib.contextmanager
    def hold(self, account_hash: str, *, wait_limit_s: float | None = None) -> Iterator[None]:
        """Hold the lock of one account. Blocks until it is free.

        Raises:
            GoogleUnavailableError: When it is not within *wait_limit_s*.
        """
        with self._guard:
            lock, user_count = self._locks.get(account_hash, (threading.Lock(), 0))
            self._locks[account_hash] = (lock, user_count + 1)
        try:
            if not lock.acquire(timeout=-1 if wait_limit_s is None else wait_limit_s):
                raise GoogleUnavailableError("another operation on the account takes too long")
            try:
                yield
            finally:
                lock.release()
        finally:
            with self._guard:
                lock, user_count = self._locks[account_hash]
                if user_count == 1:
                    del self._locks[account_hash]
                else:
                    self._locks[account_hash] = (lock, user_count - 1)
