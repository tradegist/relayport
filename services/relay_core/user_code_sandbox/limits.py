"""Limits the relay checks itself.

The same values as in ``services/user_code_sandbox/src/limits.ts``: neither side
trusts the other. ``test_limits.py`` compares the two files.
"""

MAX_TRADES = 25
MAX_CODE_BYTES = 10 * 1024
MAX_REQUEST_BYTES = 1024 * 1024
MAX_REPLY_BYTES = 1024 * 1024

MAX_CELLS = 50
MAX_CELL_CHARACTERS = 1_000
MAX_ROW_CHARACTERS = 5_000
MAX_ERROR_CHARACTERS = 500
MAX_STACK_FRAMES = 10
MAX_FUNCTION_NAME_CHARACTERS = 100

# From the first attempt to connect to the last byte of the reply, the wait for
# a turn included. A delivery can have to wait for a preview that has just
# started, and a run lasts up to 10 s with 2 s more to be killed: 24 s, and the
# time to start two processes.
DELIVERY_DEADLINE_S = 30.0
PREVIEW_DEADLINE_S = 15.0
