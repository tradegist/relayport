"""The limits on what the console asks Google for.

The endpoints of the Google integration and the notifiers' share them: both
ask Google on a user's request.
"""

from .call_queue import CallQueue

# Per owner, the calls that run and those that wait together.
MAX_CONCURRENT_CALLS = 4
MAX_WAITING_CALLS = 8
MAX_CALLS_PER_OWNER = 3

# Lists of sheets, and saves that choose another account, file or sheet. Per owner.
MAX_FILE_CHECKS_PER_MINUTE = 5
# Lists of the files to choose from: one when a form opens. Per owner.
MAX_FILE_LISTS_PER_MINUTE = 10
FILE_CHECK_LIMIT_MESSAGE = "Too many requests — try again in a minute"

# How long to wait after a refusal because every place is taken: a call lasts
# a few seconds.
QUEUE_RETRY_AFTER_S = 5
QUEUE_FULL_MESSAGE = "Too many requests at the moment. Try again in a few seconds"


def build_google_call_queue() -> CallQueue:
    return CallQueue(
        max_concurrent=MAX_CONCURRENT_CALLS, max_waiting=MAX_WAITING_CALLS,
        max_per_owner=MAX_CALLS_PER_OWNER, thread_name_prefix="google",
    )
