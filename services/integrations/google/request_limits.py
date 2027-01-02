"""How many requests a minute this deployment sends to Google Sheets.

Google allows a project 300 writes and 300 reads a minute, and 60 of each per
user, which seems to mean per Google account. Every write comes with one read
(the sheet's current name), so the writes and the other reads share the 300:

    writes, each with its read — 250 in total, 50 per Google account
    other reads                — 40 in total, 8 per Google account and per user

Of the writes, each user who has an enabled notifier is guaranteed 5 a minute.
The rest is shared by all. Inside the 50 of one Google account the same rule
holds between the users who connected it, so none can shut another out. A user
without an enabled notifier writes test rows only, from what is shared; when
nothing is shared they have the part they would have with a notifier.

The other reads have no guaranteed part: there are fewer of them than users.
A user's accounts together get no more than one account, so that a user with
several accounts does not take the reads of everybody.

A request counts from when its place is taken until 60 seconds after it was
last used. Google does not say how it measures its minute: counted this way,
no 60 seconds ever hold more requests than the limit.

Taking a place never waits. In memory: a restart forgets the last minute, and
Google's own refusal is then handled as a wait like any other.
"""

import logging
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Literal

from relay_core.owner_id import OwnerId

from .errors import GoogleTooManyRequestsError

log = logging.getLogger("google.request_limits")

WINDOW_S = 60.0
MAX_WRITES = 250
MAX_WRITES_PER_ACCOUNT = 50
GUARANTEED_WRITES_PER_OWNER = 5
MAX_OTHER_READS = 40
MAX_OTHER_READS_PER_ACCOUNT = 8
MAX_OTHER_READS_PER_OWNER = 8

# A place that is held has no known end, so the next look comes this late at least.
_MIN_WAIT_S = 1.0

# The totals of the deployment, which only a larger quota at Google can raise.
DeploymentTotal = Literal["writes", "other_reads"]


class RequestLimitError(GoogleTooManyRequestsError):
    """RelayPort's own limit is reached: nothing was sent to Google."""

    def __init__(self, wait_s: float) -> None:
        super().__init__("the limit on requests is reached", wait_s=wait_s)


@dataclass(eq=False, slots=True)
class _CountedRequest:
    owner_id: OwnerId
    account_hash: str = field(repr=False)
    # None while its place is held.
    counts_until: float | None = None


class CountedWritePlace:
    """The right to send one write, and the read that comes before it.

    Counted by the ``RequestLimits`` it was taken from. Implements
    ``WritePlace`` of ``relay_core.notifier.queued_notifier``. Whoever takes it
    must call ``release``, once.
    """

    def __init__(self, limits: "RequestLimits", request: _CountedRequest) -> None:
        self._limits = limits
        self._request = request
        self._was_used = False

    def mark_used(self) -> None:
        """Say that a request is about to be sent: the place then counts."""
        self._was_used = True

    def release(self) -> None:
        """End the place. One that was not used is given back at once."""
        self._limits._end_write(self._request, was_used=self._was_used)


def _guaranteed_share(limit: int, owner_count: int) -> int:
    """What each of *owner_count* owners is guaranteed of *limit*."""
    if owner_count == 0:
        return GUARANTEED_WRITES_PER_OWNER
    return min(GUARANTEED_WRITES_PER_OWNER, limit // owner_count)


def _has_room(
    requests: Collection[_CountedRequest],
    owner_id: OwnerId,
    *,
    limit: int,
    guaranteed_owner_ids: Collection[OwnerId],
) -> bool:
    """Whether *owner_id* may add one to *requests*, without the guaranteed part of others.

    Derived from the counts alone, so an owner who joins or leaves within the
    minute changes the split at once. The limit itself always holds.
    """
    if len(requests) >= limit:
        return False
    share = _guaranteed_share(limit, len(guaranteed_owner_ids))
    counts: dict[OwnerId, int] = {}
    for request in requests:
        counts[request.owner_id] = counts.get(request.owner_id, 0) + 1
    if owner_id in guaranteed_owner_ids and counts.get(owner_id, 0) < share:
        return True
    shared_count = sum(
        max(count - share, 0) if counted_owner_id in guaranteed_owner_ids else count
        for counted_owner_id, count in counts.items()
    )
    if shared_count < limit - share * len(guaranteed_owner_ids):
        return True
    # Nothing is shared. An owner who is not among the guaranteed ones still has
    # the part they would have as one more of them: with 50 owners of 5 writes
    # each, the test row of a notifier that is not enabled yet would never be
    # written.
    return (
        owner_id not in guaranteed_owner_ids
        and counts.get(owner_id, 0) < _guaranteed_share(limit, len(guaranteed_owner_ids) + 1)
    )


class RequestLimits:
    """Counts the requests of the last minute. One per process."""

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        on_total_reached: Callable[[DeploymentTotal], None] | None = None,
    ) -> None:
        """*on_total_reached* is called, without the lock, each time a total of
        the deployment refuses a request. Not for the limit of one account or
        user."""
        self._monotonic = monotonic
        self._on_total_reached = on_total_reached
        self._lock = threading.Lock()
        self._writes: list[_CountedRequest] = []
        self._other_reads: list[_CountedRequest] = []

    def take_write(
        self,
        owner_id: OwnerId,
        account_hash: str,
        *,
        owner_ids_with_notifier: Collection[OwnerId],
        owner_ids_of_account: Collection[OwnerId],
    ) -> CountedWritePlace:
        """Take the place of one write.

        *owner_ids_with_notifier* have an enabled notifier, and
        *owner_ids_of_account* connected this Google account.

        Raises:
            RequestLimitError: There is none now.
        """
        with self._lock:
            self._writes = self._still_counting(self._writes)
            of_account = [
                write for write in self._writes if write.account_hash == account_hash
            ]
            is_total_reached = len(self._writes) >= MAX_WRITES
            if not _has_room(
                of_account, owner_id, limit=MAX_WRITES_PER_ACCOUNT,
                guaranteed_owner_ids=owner_ids_of_account,
            ):
                blocking: list[_CountedRequest] | None = of_account
            elif not _has_room(
                self._writes, owner_id, limit=MAX_WRITES,
                guaranteed_owner_ids=owner_ids_with_notifier,
            ):
                blocking = self._writes
            else:
                blocking = None
            if blocking is None:
                request = _CountedRequest(owner_id, account_hash)
                self._writes.append(request)
                return CountedWritePlace(self, request)
            wait_s = self._wait_s(blocking)
        if is_total_reached:
            self._tell_total_reached("writes")
        raise RequestLimitError(wait_s)

    def take_other_read(self, owner_id: OwnerId, account_hash: str) -> None:
        """Count one read that no write comes with, right before it is sent.

        Raises:
            RequestLimitError: None may be sent now.
        """
        with self._lock:
            self._other_reads = self._still_counting(self._other_reads)
            of_account = [
                read for read in self._other_reads if read.account_hash == account_hash
            ]
            of_owner = [read for read in self._other_reads if read.owner_id == owner_id]
            is_total_reached = len(self._other_reads) >= MAX_OTHER_READS
            if is_total_reached:
                blocking: list[_CountedRequest] | None = self._other_reads
            elif len(of_account) >= MAX_OTHER_READS_PER_ACCOUNT:
                blocking = of_account
            elif len(of_owner) >= MAX_OTHER_READS_PER_OWNER:
                blocking = of_owner
            else:
                blocking = None
            if blocking is None:
                self._other_reads.append(_CountedRequest(
                    owner_id, account_hash, counts_until=self._monotonic() + WINDOW_S,
                ))
                return
            wait_s = self._wait_s(blocking)
        if is_total_reached:
            self._tell_total_reached("other_reads")
        raise RequestLimitError(wait_s)

    def _end_write(self, request: _CountedRequest, *, was_used: bool) -> None:
        with self._lock:
            if was_used:
                request.counts_until = self._monotonic() + WINDOW_S
            elif request in self._writes:
                self._writes.remove(request)

    def _still_counting(self, requests: list[_CountedRequest]) -> list[_CountedRequest]:
        now = self._monotonic()
        return [
            request for request in requests
            if request.counts_until is None or request.counts_until > now
        ]

    def _wait_s(self, blocking: Collection[_CountedRequest]) -> float:
        """Seconds until the first of *blocking* no longer counts."""
        ends = [
            request.counts_until for request in blocking if request.counts_until is not None
        ]
        if not ends:
            return _MIN_WAIT_S
        return max(min(ends) - self._monotonic(), _MIN_WAIT_S)

    def _tell_total_reached(self, total: DeploymentTotal) -> None:
        log.warning("The requests to Google of the last minute reached the total (%s)", total)
        if self._on_total_reached is not None:
            self._on_total_reached(total)
