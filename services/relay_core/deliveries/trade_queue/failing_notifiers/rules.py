"""When a notifier that keeps failing is warned about, and paused.

It is paused when all of this is true:

    1. No trade was written since its first failure, 7 days ago or more, or as
       many days as it keeps unsent trades if that is more.
    2. A try failed within the last 24 hours. Without trades there are no
       tries, and it is left alone.
    3. That try came after its owner last saved it or connected its account
       again: they may just have repaired it.
    4. Its owner had to be warned 24 hours ago or more. A relay that was
       stopped for days warns first, and pauses a day later.

A save forgets the last failure and not the first one, so 2 covers 3.
"""

from dataclasses import dataclass
from datetime import datetime

from ..limits import PAUSE_RECENT_FAILURE_S, PAUSE_WARNING_S, pause_after_days
from ..store import NotifierQueueState


@dataclass(frozen=True, slots=True)
class FailingNotifier:
    """What decides whether a failing notifier is paused. Times are epoch seconds."""

    failing_since: int
    last_counted_failure_at: int | None
    warning_due_since: int | None
    pause_after_days: int

    @property
    def _earliest_pause_at(self) -> int:
        return self.failing_since + self.pause_after_days * 86400

    @property
    def pauses_at(self) -> int | None:
        """From when the next failure pauses it. None while no warning is due."""
        if self.warning_due_since is None:
            return None
        return max(self._earliest_pause_at, self.warning_due_since + PAUSE_WARNING_S)

    def has_failed_recently(self, now: int) -> bool:
        return (
            self.last_counted_failure_at is not None
            and now - self.last_counted_failure_at <= PAUSE_RECENT_FAILURE_S
        )

    def needs_warning(self, now: int) -> bool:
        """Whether its owner has to be warned from now on."""
        return (
            self.warning_due_since is None
            and now >= self._earliest_pause_at - PAUSE_WARNING_S
            and self.has_failed_recently(now)
        )

    def can_join_warning(self, now: int) -> bool:
        """Whether a warning about another notifier can cover this one too.

        It needs one of its own within a day.
        """
        return (
            self.warning_due_since is None
            and now >= self._earliest_pause_at - 2 * PAUSE_WARNING_S
            and self.has_failed_recently(now)
        )

    def is_warning_outdated(self, now: int) -> bool:
        """Whether the pause moved away since: the notifier now keeps trades for longer."""
        return (
            self.warning_due_since is not None
            and now < self._earliest_pause_at - 2 * PAUSE_WARNING_S
        )

    def must_be_paused(self, now: int) -> bool:
        return (
            self.pauses_at is not None and now >= self.pauses_at and self.has_failed_recently(now)
        )


def to_epoch(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


def is_older_than_turning_on(state: NotifierQueueState, turned_on_at: str | None) -> bool:
    """Whether the first failure in *state* came before the notifier was last turned on.

    Turning it on forgets its failures. When the deliveries db could not be
    written at that moment they are still there, and count for nothing.
    """
    return (
        state.failing_since is not None and turned_on_at is not None
        and state.failing_since < to_epoch(turned_on_at)
    )


def find_failing_notifier(
    state: NotifierQueueState, *, turned_on_at: str | None, keep_unsent_days: int,
) -> FailingNotifier | None:
    """Return what the queue knows of a notifier that fails. None when it does not."""
    if state.failing_since is None or is_older_than_turning_on(state, turned_on_at):
        return None
    return FailingNotifier(
        failing_since=state.failing_since,
        last_counted_failure_at=state.last_counted_failure_at,
        warning_due_since=state.pause_warning_due_since,
        pause_after_days=pause_after_days(keep_unsent_days),
    )
