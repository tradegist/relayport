"""Opening a SQLite file in write-ahead mode."""

import sqlite3
import time

# As long as a connection waits for another one's write (``timeout=5.0``).
SWITCH_WAIT_LIMIT_S = 5.0
_RETRY_INTERVAL_S = 0.01
# The low byte of an extended error code is its primary code.
_PRIMARY_CODE_MASK = 0xFF


def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
    """Whether SQLite refused because the file is locked.

    An error that SQLite did not raise itself carries no code, and is not one.
    """
    code: int | None = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & _PRIMARY_CODE_MASK == sqlite3.SQLITE_BUSY


def switch_to_write_ahead_mode(
    conn: sqlite3.Connection, *, wait_limit_s: float = SWITCH_WAIT_LIMIT_S,
) -> None:
    """Put the file of *conn* in write-ahead mode.

    A file keeps the mode, so this changes something for a new file only, and
    reads otherwise. When several connections switch the same new file at
    once, SQLite can refuse all but one at once with "database is locked",
    whatever their ``timeout``: it does not wait where two could wait for each
    other. So the switch is tried again here.

    Called on every connection open of the console db, the deliveries db and
    the dedup db.

    Blocks the calling thread. No transaction may be open on *conn*.

    Raises:
        sqlite3.OperationalError: When the file is still locked after
            *wait_limit_s*, or for any other error, at once.
    """
    deadline = time.monotonic() + wait_limit_s
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if not _is_locked_error(exc) or time.monotonic() >= deadline:
                raise
        time.sleep(_RETRY_INTERVAL_S)
