"""The tables of the trade queue, in the deliveries db.

The delivery row itself (state ``waiting``, the counts, until when it is
kept) is in the ``deliveries`` table. This module imports nothing of the
package: ``deliveries.store`` creates these tables with its own.
"""

import sqlite3

# Each has an ``owner_id`` column.
TRADE_QUEUE_TABLES = frozenset({
    "trade_queue_parts",
    "trade_queue_seen_trades",
    "trade_queue_direct_sends",
    "trade_queue_notifiers",
    "trade_queue_emails",
    "trade_queue_row_counts",
    "user_code_runs",
})


def create_trade_queue_schema(conn: sqlite3.Connection) -> None:
    """Create every table and index that is missing. Does not commit."""
    # The trades of a waiting delivery, in parts of at most 25. A part is
    # deleted in the transaction that counts its trades as written or lost.
    #   unanswered_send_count — sends of this part in a row that got no
    #       answer, the one that may be going on included.
    #   sending_since — when the worker last committed that it is about to
    #       send this part. NULL when no send is going on.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS trade_queue_parts ("
        "  owner_id TEXT NOT NULL,"
        "  relay_id TEXT NOT NULL,"
        "  delivery_id TEXT NOT NULL,"
        "  notifier_id TEXT NOT NULL,"
        "  replay_id TEXT NOT NULL,"
        "  part_number INTEGER NOT NULL,"
        "  trade_count INTEGER NOT NULL,"
        "  stored_bytes INTEGER NOT NULL,"
        "  unanswered_send_count INTEGER NOT NULL,"
        "  sending_since INTEGER,"
        "  trades TEXT NOT NULL,"
        "  PRIMARY KEY (owner_id, relay_id, delivery_id, notifier_id, replay_id, part_number)"
        ")"
    )
    # Every trade a notifier was queued or written directly, by a hash of
    # its broker identifiers. A re-send by an engine is not queued again.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS trade_queue_seen_trades ("
        "  owner_id TEXT NOT NULL,"
        "  relay_id TEXT NOT NULL,"
        "  notifier_id TEXT NOT NULL,"
        "  trade_hash TEXT NOT NULL,"
        "  seen_at INTEGER NOT NULL,"
        "  PRIMARY KEY (owner_id, relay_id, notifier_id, trade_hash)"
        ")"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS trade_queue_seen_trades_by_time"
        " ON trade_queue_seen_trades (seen_at)"
    )
    # The direct sends in a row of one trade that got no answer, the one that
    # may be going on included. By trade and not by delivery: an engine often
    # sends the same trade again under another delivery id. An answer deletes
    # the row; it stays when the trade was given up.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS trade_queue_direct_sends ("
        "  owner_id TEXT NOT NULL,"
        "  relay_id TEXT NOT NULL,"
        "  notifier_id TEXT NOT NULL,"
        "  trade_hash TEXT NOT NULL,"
        "  unanswered_send_count INTEGER NOT NULL,"
        "  last_sent_at INTEGER NOT NULL,"
        "  PRIMARY KEY (owner_id, relay_id, notifier_id, trade_hash)"
        ")"
    )
    # What the queue knows about a notifier as a whole.
    #   try_round  — goes up when the owner saves the notifier: a failure of
    #       an attempt that began before the save does not delay the next try.
    #   held_until, hold_cause — none of its trades is tried before then: after
    #       a failure, or because it waits for a turn or a limit.
    #   hold_failure_count — failures in a row that held it back.
    #   last_failure_at — when a write for it last failed, for any cause.
    #   failing_since — its first failure that counts towards a pause since its last
    #       success, or since it was turned on (``failing_notifiers``).
    #   last_counted_failure_at — the last one that counts, since the last save.
    #   pause_warning_due_since — when its owner first had to be warned of the pause.
    #   sending_directly_since — a direct send may be going on since then.
    #   code_error, code_error_at — the last error of the user's code, encrypted, and
    #       when it came. NULL once a trade is written and none that failed still
    #       waits, and while its owner does not want it saved.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS trade_queue_notifiers ("
        "  owner_id TEXT NOT NULL,"
        "  notifier_id TEXT NOT NULL,"
        "  try_round INTEGER NOT NULL,"
        "  held_until INTEGER,"
        "  hold_cause TEXT,"
        "  hold_failure_count INTEGER NOT NULL,"
        "  first_failure_at INTEGER,"
        "  last_failure_at INTEGER,"
        "  last_success_at INTEGER,"
        "  failing_since INTEGER,"
        "  last_counted_failure_at INTEGER,"
        "  pause_warning_due_since INTEGER,"
        "  sending_directly_since INTEGER,"
        "  code_error TEXT,"
        "  code_error_at INTEGER,"
        "  PRIMARY KEY (owner_id, notifier_id)"
        ")"
    )
    # When each kind of email was last sent about a notifier. The notifier
    # id is empty for an email about the owner's queue as a whole.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS trade_queue_emails ("
        "  owner_id TEXT NOT NULL,"
        "  notifier_id TEXT NOT NULL,"
        "  kind TEXT NOT NULL,"
        "  sent_at INTEGER NOT NULL,"
        "  PRIMARY KEY (owner_id, notifier_id, kind)"
        ")"
    )
    # How many rows each owner wrote in a minute of the clock, for the limit per
    # hour. Counted before the write, and given back when nothing was written.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS trade_queue_row_counts ("
        "  owner_id TEXT NOT NULL,"
        "  counted_minute INTEGER NOT NULL,"
        "  row_count INTEGER NOT NULL,"
        "  PRIMARY KEY (owner_id, counted_minute)"
        ")"
    )
    # One row per run of a user's code for a delivery. Sizes, times and the
    # outcome: never the code, a cell, an error text or anything of a trade.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_code_runs ("
        "  owner_id TEXT NOT NULL,"
        "  notifier_id TEXT NOT NULL,"
        "  ran_at INTEGER NOT NULL,"
        "  trade_count INTEGER NOT NULL,"
        "  request_bytes INTEGER NOT NULL,"
        "  waited_ms INTEGER NOT NULL,"
        "  ran_ms INTEGER NOT NULL,"
        "  outcome TEXT NOT NULL"
        ")"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS user_code_runs_by_owner"
        " ON user_code_runs (owner_id, ran_at)"
    )
