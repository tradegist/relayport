"""Every number of the trade queue. Constants until the admin can change limits."""

from typing import Literal

# A limit that keeps trades waiting. Reaching one is not a failure.
#   writes_per_minute — writes to the destination.
#   rows_per_hour     — trades written for one owner.
WriteLimit = Literal["writes_per_minute", "rows_per_hour"]

# A part holds at most this many trades: what one run of the user's code takes.
MAX_PART_TRADES = 25
# And at most this much stored JSON, so that it fits in one request to the
# user code sandbox (1 MiB) next to the largest code (10 KiB). A single trade
# that is larger is a part of its own.
MAX_PART_BYTES = 900 * 1024

# Per owner. A payload is taken whole while the owner is below both, so
# either can be passed by one payload.
MAX_WAITING_TRADES = 5_000
MAX_WAITING_BYTES = 64 * 1024 * 1024
# From here on the owner is told.
NEARLY_FULL_WAITING_TRADES = 4_000

# Seconds to wait after each failure in a row: 1, 5 and 15 minutes, 1 hour,
# then every 6 hours for as long as the trade is kept.
RETRY_DELAYS_S: tuple[int, ...] = (60, 300, 900, 3600)
LAST_RETRY_DELAY_S = 6 * 3600

# After a failure that is the host's to fix, and while a notifier cannot be
# written to for a reason that is not a failure (paused, another relay).
SERVER_FAILURE_RETRY_DELAY_S = 60
NOT_SENDABLE_RETRY_DELAY_S = 60

# Sends of one part in a row without an answer, after which it is given up:
# the destination may have written it each time.
MAX_UNANSWERED_SENDS = 3
# Seconds to wait at least after the first and the second of them: 15 minutes,
# then 1 hour. A destination that does not answer for some minutes must not
# use up the three sends, which the schedule above would allow within six.
UNANSWERED_SEND_DELAYS_S: tuple[int, ...] = (900, 3600)

# Expiry leaves alone a part that committed "about to send" less than this
# long ago: longer than a write can wait for its answer (60 s).
SENDING_GRACE_S = 120

WORKER_THREAD_COUNT = 4
# The worker is woken when a trade is queued. This is for what became due
# by the passing of time.
WORKER_LOOK_INTERVAL_S = 30.0

UPKEEP_INTERVAL_S = 60.0

# The host is told when a trade that is due has waited this long for its turn.
LATE_AFTER_S = 15 * 60

# At most one email per notifier about trades that were not delivered, and
# one about a notifier that starts to fail.
LOSS_EMAIL_INTERVAL_S = 24 * 3600
FIRST_FAILURE_EMAIL_INTERVAL_S = 24 * 3600
NEARLY_FULL_EMAIL_INTERVAL_S = 24 * 3600

CODE_RUN_RETENTION_DAYS = 30
MAX_CODE_RUNS_PER_OWNER = 10_000

# Trades written for one owner in an hour. Counted per minute of the clock, so
# one can count for up to a minute longer.
MAX_ROWS_PER_HOUR = 1_000

# RelayPort pauses a notifier that wrote no trade for this many days, or for as
# many as it keeps unsent trades when that is more.
PAUSE_AFTER_DAYS = 7
# Its owner is warned this long before.
PAUSE_WARNING_S = 24 * 3600
# And only if a try failed this recently: tries come every 6 hours, and a notifier
# without a trade to write is left alone.
PAUSE_RECENT_FAILURE_S = 24 * 3600
PAUSE_EMAIL_INTERVAL_S = 3600
PAUSE_LOOK_INTERVAL_S = 60.0

# How long a stop of the relay waits for the writes that are going on.
# Docker kills the process 10 s after its stop signal.
STOP_WAIT_S = 8.0


def pause_after_days(keep_unsent_days: int) -> int:
    """Days a notifier that keeps unsent trades for *keep_unsent_days* may fail."""
    return max(PAUSE_AFTER_DAYS, keep_unsent_days)


def retry_delay_s(failure_count: int) -> int:
    """Seconds to wait after the *failure_count*-th failure in a row (1 = the first)."""
    if failure_count < 1:
        raise ValueError(f"There is no delay after {failure_count} failures")
    if failure_count <= len(RETRY_DELAYS_S):
        return RETRY_DELAYS_S[failure_count - 1]
    return LAST_RETRY_DELAY_S


def unanswered_send_delay_s(unanswered_send_count: int) -> int:
    """Seconds to wait at least after a send of a part that got no answer.

    *unanswered_send_count* is how many the part has had in a row (1 = the
    first). The wait of the schedule applies when it is longer.
    """
    if unanswered_send_count < 1:
        raise ValueError(
            f"There is no delay after {unanswered_send_count} sends without an answer",
        )
    return UNANSWERED_SEND_DELAYS_S[
        min(unanswered_send_count, len(UNANSWERED_SEND_DELAYS_S)) - 1
    ]
