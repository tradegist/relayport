"""Trade queue — the jobs that go through every owner's rows.

The worker, the upkeep thread and the start use this module. Its functions
find rows whoever owns them, end the ones whose time is up, count, clean
up, and change which key a value is encrypted with. What is then done with a
waiting trade goes through an ``OwnedTradeQueue`` bound to its owner.

Code that serves a user must not import this module: nothing in
``relay_core.console`` does, and a test keeps it so.
"""

import sqlite3
from dataclasses import dataclass
from typing import get_args

from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.stored_value import DamagedValueError, find_key_id, to_current_key
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import (
    column_names,
    overwrite_deleted_content,
    write_transaction,
)

from ..store import WAITING_BY_NEXT_ATTEMPT_INDEX, DeliveryKey
from .limits import MAX_CODE_RUNS_PER_OWNER, WriteLimit
from .store import code_error_place, error_detail_place, part_place

# Shown to the owner. Also true when the owner has just set fewer days, or 0.
EXPIRED_ERROR = (
    "Some trades were deleted: they could not be written within the time this notifier keeps them."
)
UNREADABLE_ERROR = "Stored trades cannot be read"


@dataclass(frozen=True, slots=True)
class DueNotifier:
    """A notifier with at least one waiting delivery that is due."""

    owner_id: OwnerId
    notifier_id: str
    # When the one that is due longest became due.
    oldest_due_at: int


# The waiting deliveries, through the index that has each notifier's in the
# order in which they are due. The condition on the state is the index's own,
# word for word: SQLite ignores a partial index otherwise.
_WAITING_DELIVERIES = f"deliveries INDEXED BY {WAITING_BY_NEXT_ATTEMPT_INDEX} WHERE state = 'waiting'"

# Every notifier with a waiting delivery, one row each. Each step goes straight
# to the first delivery of the next notifier: the owner's next notifier, or
# else the first notifier of the next owner. A ``GROUP BY`` would read every
# waiting delivery to name the same notifiers.
_NOTIFIERS_WITH_WAITING_DELIVERIES = (
    "waiting_notifier(owner_id, notifier_id) AS ("
    "  SELECT owner_id, notifier_id FROM ("
    f"   SELECT owner_id, notifier_id FROM {_WAITING_DELIVERIES}"
    "    ORDER BY owner_id, notifier_id LIMIT 1)"
    "  UNION ALL"
    "  SELECT next.owner_id, next.notifier_id FROM waiting_notifier"
    "   JOIN deliveries AS next ON next.rowid = COALESCE("
    f"    (SELECT rowid FROM {_WAITING_DELIVERIES}"
    "      AND owner_id = waiting_notifier.owner_id"
    "      AND notifier_id > waiting_notifier.notifier_id"
    "     ORDER BY notifier_id LIMIT 1),"
    f"    (SELECT rowid FROM {_WAITING_DELIVERIES}"
    "      AND owner_id > waiting_notifier.owner_id"
    "     ORDER BY owner_id, notifier_id LIMIT 1))"
    ")"
)


def list_due_notifiers_of_all_owners(conn: sqlite3.Connection, now: int) -> list[DueNotifier]:
    """Return every notifier that has a waiting delivery to try now.

    Without those that are held back, and without the deliveries whose time
    is up: expiry ends those.

    Each turn of each thread of the worker asks, under the lock of the
    claims. It reads the first due delivery of each notifier and no other,
    so a full queue costs what a short one does. A delivery whose time is
    up and that expiry has not ended yet is read on the way to it.
    """
    return [
        DueNotifier(OwnerId(owner_id), notifier_id, oldest_due_at)
        for owner_id, notifier_id, oldest_due_at in conn.execute(
            f"WITH RECURSIVE {_NOTIFIERS_WITH_WAITING_DELIVERIES},"
            " due_notifier(owner_id, notifier_id, oldest_due_at) AS ("
            "  SELECT owner_id, notifier_id,"
            f"   (SELECT next_attempt_at FROM {_WAITING_DELIVERIES}"
            "     AND owner_id = waiting_notifier.owner_id"
            "     AND notifier_id = waiting_notifier.notifier_id"
            "     AND next_attempt_at <= :now AND keep_until > :now"
            "    ORDER BY next_attempt_at LIMIT 1)"
            "  FROM waiting_notifier"
            " )"
            " SELECT owner_id, notifier_id, oldest_due_at FROM due_notifier"
            " WHERE oldest_due_at IS NOT NULL"
            "  AND NOT EXISTS (SELECT 1 FROM trade_queue_notifiers AS notifier"
            "   WHERE notifier.owner_id = due_notifier.owner_id"
            "    AND notifier.notifier_id = due_notifier.notifier_id"
            "    AND notifier.held_until > :now)",
            {"now": now},
        ).fetchall()
    ]


def find_next_wait_end_of_all_owners(conn: sqlite3.Connection, now: int) -> int | None:
    """Return when the first notifier that waits for a turn or a limit can be tried.

    A wait can be much shorter than the time between two looks for due
    trades. None when no notifier with waiting trades is in one.
    """
    wait_causes = (*get_args(WriteLimit), "turn")
    row = conn.execute(
        "SELECT MIN(held_until) FROM trade_queue_notifiers AS notifier"
        f" WHERE held_until > ? AND hold_cause IN ({', '.join('?' * len(wait_causes))})"
        "  AND EXISTS (SELECT 1 FROM deliveries"
        "   WHERE deliveries.owner_id = notifier.owner_id"
        "    AND deliveries.notifier_id = notifier.notifier_id AND state = 'waiting')",
        (now, *wait_causes),
    ).fetchone()
    wait_end: int | None = row[0]
    return wait_end


@dataclass(frozen=True, slots=True)
class NotifierToCheck:
    """A notifier of which the queue keeps something that its settings decide on."""

    owner_id: OwnerId
    notifier_id: str


def list_notifiers_to_check_of_all_owners(conn: sqlite3.Connection) -> list[NotifierToCheck]:
    """Return every notifier with a waiting delivery, or the last error of its code kept."""
    return [
        NotifierToCheck(OwnerId(owner_id), notifier_id)
        for owner_id, notifier_id in conn.execute(
            "SELECT owner_id, notifier_id FROM deliveries WHERE state = 'waiting'"
            " UNION SELECT owner_id, notifier_id FROM trade_queue_notifiers"
            " WHERE code_error IS NOT NULL",
        ).fetchall()
    ]


def list_failing_notifiers_of_all_owners(conn: sqlite3.Connection) -> list[tuple[OwnerId, str]]:
    """Return ``(owner, notifier id)`` of every notifier with a failure that counts.

    A failure counts towards a pause (``failing_notifiers``) until a trade is
    written. The one that fails longest comes first.
    """
    return [
        (OwnerId(owner_id), notifier_id)
        for owner_id, notifier_id in conn.execute(
            "SELECT owner_id, notifier_id FROM trade_queue_notifiers"
            " WHERE failing_since IS NOT NULL ORDER BY failing_since",
        ).fetchall()
    ]


def expire_deliveries_of_all_owners(
    conn: sqlite3.Connection, *, now: int, sending_grace_s: int,
) -> int:
    """End every waiting delivery whose time is up. Returns how many.

    Its remaining trades are deleted and counted as lost. Plain SQL: nothing
    is decrypted and no notifier is looked up, so it works whatever state
    the rest is in. One transaction per delivery, so the write lock is never
    held for long.

    A delivery with a part that committed "about to send" less than
    *sending_grace_s* ago is left for the next call: that write may still
    succeed, and its trades must not be recorded as lost. The worker begins
    no new send for a delivery whose time is up.
    """
    # What is deleted here must not be left in the file.
    overwrite_deleted_content(conn)
    expired = conn.execute(
        "SELECT rowid FROM deliveries WHERE state = 'waiting' AND keep_until <= ?", (now,),
    ).fetchall()
    ended_count = 0
    for (row_id,) in expired:
        with write_transaction(conn):
            is_ended = conn.execute(
                "UPDATE deliveries SET state = 'failed', is_resent_by_engine = 0,"
                "  lost_trade_count = trade_count - written_trade_count, stored_bytes = 0,"
                "  last_error = ?, error_detail = NULL, next_attempt_at = NULL, updated_at = ?"
                " WHERE rowid = ? AND state = 'waiting' AND keep_until <= ?"
                "  AND NOT EXISTS (SELECT 1 FROM trade_queue_parts AS part"
                "   WHERE part.owner_id = deliveries.owner_id"
                "    AND part.relay_id = deliveries.relay_id"
                "    AND part.delivery_id = deliveries.delivery_id"
                "    AND part.notifier_id = deliveries.notifier_id"
                "    AND part.replay_id = deliveries.replay_id"
                "    AND part.sending_since > ?)",
                (EXPIRED_ERROR, now, row_id, now, now - sending_grace_s),
            ).rowcount
            if is_ended:
                conn.execute(
                    "DELETE FROM trade_queue_parts"
                    " WHERE (owner_id, relay_id, delivery_id, notifier_id, replay_id) IN ("
                    "  SELECT owner_id, relay_id, delivery_id, notifier_id, replay_id"
                    "  FROM deliveries WHERE rowid = ?)",
                    (row_id,),
                )
                ended_count += 1
    return ended_count


@dataclass(frozen=True, slots=True)
class NotifierWithLosses:
    """A notifier with deliveries that lost trades and were not reported yet."""

    owner_id: OwnerId
    notifier_id: str
    notifier_name: str


def list_notifiers_with_unreported_losses_of_all_owners(
    conn: sqlite3.Connection,
) -> list[NotifierWithLosses]:
    """Return every notifier whose owner has losses to be told about."""
    return [
        NotifierWithLosses(OwnerId(owner_id), notifier_id, notifier_name)
        for owner_id, notifier_id, notifier_name in conn.execute(
            "SELECT owner_id, notifier_id, MAX(notifier_name) FROM deliveries"
            " WHERE state = 'failed' AND queued_at IS NOT NULL"
            "  AND is_resent_by_engine = 0 AND is_loss_reported = 0"
            " GROUP BY owner_id, notifier_id",
        ).fetchall()
    ]


@dataclass(frozen=True, slots=True)
class OwnerQueueNumbers:
    """How much one owner has waiting, and since when the oldest is due."""

    owner_id: OwnerId
    waiting_trade_count: int
    # When the delivery that is due longest became due: its own next try, or
    # the end of the time its notifier was held back for its owner to fix,
    # whichever is later. None when none is due: those that still wait for
    # either are left out.
    oldest_due_at: int | None


def read_queue_numbers_of_all_owners(
    conn: sqlite3.Connection, now: int,
) -> list[OwnerQueueNumbers]:
    """Return the numbers of every owner who has trades waiting.

    A notifier that is held back for a server failure still counts
    as due: its trades are late, and it is the host's to fix.
    """
    return [
        OwnerQueueNumbers(OwnerId(owner_id), waiting_trade_count, oldest_due_at)
        for owner_id, waiting_trade_count, oldest_due_at in conn.execute(
            "SELECT owner_id,"
            "  SUM(trade_count - written_trade_count - lost_trade_count),"
            "  MIN(CASE WHEN next_attempt_at <= ? AND keep_until > ?"
            "   AND NOT EXISTS (SELECT 1 FROM trade_queue_notifiers AS notifier"
            "    WHERE notifier.owner_id = deliveries.owner_id"
            "     AND notifier.notifier_id = deliveries.notifier_id"
            "     AND notifier.held_until > ? AND notifier.hold_cause != 'server')"
            "   THEN MAX(next_attempt_at, COALESCE((SELECT held_until"
            "    FROM trade_queue_notifiers AS notifier"
            "    WHERE notifier.owner_id = deliveries.owner_id"
            "     AND notifier.notifier_id = deliveries.notifier_id"
            "     AND notifier.hold_cause != 'server'), 0)) END)"
            " FROM deliveries WHERE state = 'waiting' GROUP BY owner_id",
            (now, now, now),
        ).fetchall()
    ]


def prune_trade_queue_of_all_owners(
    conn: sqlite3.Connection, *, seen_trade_days: int, code_run_days: int,
    code_error_days: int, now: int,
) -> None:
    """Delete what the queue no longer needs, for every owner. Commits.

    The hashes of the trades it saw and the counts of their direct sends,
    after *seen_trade_days*: an engine sends a trade again within hours, not
    weeks. The numbers of the runs of
    users' code, after *code_run_days* and beyond ``MAX_CODE_RUNS_PER_OWNER``
    per owner. The last error of a notifier's code, after *code_error_days*: one
    that is off or gets no trade would otherwise keep it for good.
    """
    # An error can quote a trade: not left in the file.
    overwrite_deleted_content(conn)
    with write_transaction(conn):
        conn.execute(
            "DELETE FROM trade_queue_seen_trades WHERE seen_at < ?",
            (now - seen_trade_days * 86400,),
        )
        conn.execute(
            "DELETE FROM trade_queue_direct_sends WHERE last_sent_at < ?",
            (now - seen_trade_days * 86400,),
        )
        conn.execute(
            "DELETE FROM trade_queue_row_counts WHERE counted_minute < ?",
            (now // 60 - 60,),
        )
        conn.execute(
            "UPDATE trade_queue_notifiers SET code_error = NULL, code_error_at = NULL"
            " WHERE code_error_at < ?",
            (now - code_error_days * 86400,),
        )
        conn.execute(
            "DELETE FROM user_code_runs WHERE ran_at < ?", (now - code_run_days * 86400,),
        )
        conn.execute(
            "DELETE FROM user_code_runs WHERE rowid IN ("
            " SELECT rowid FROM ("
            "  SELECT rowid, ROW_NUMBER() OVER ("
            "   PARTITION BY owner_id ORDER BY ran_at DESC, rowid DESC) AS position"
            "  FROM user_code_runs)"
            " WHERE position > ?)",
            (MAX_CODE_RUNS_PER_OWNER,),
        )


def truncate_write_ahead_file(conn: sqlite3.Connection) -> bool:
    """Empty the file SQLite writes ahead to, where deleted trades can remain.

    A deleted part is overwritten in the database file, but the pages that
    held it stay in the -wal file until SQLite starts that file again.
    Returns False when a reader kept it from being emptied: the next call
    tries again.
    """
    is_busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    return not is_busy


# ── Encryption, at startup only ──────────────────────────────────────


def find_trade_queue_key_ids_of_all_owners(conn: sqlite3.Connection) -> set[str]:
    """Return the id of every key that a waiting part, an error detail or a code error names.

    Reads a file of any version, also one without these columns.
    """
    stored_values: list[str] = []
    if "trades" in column_names(conn, "trade_queue_parts"):
        stored_values += [
            stored for (stored,) in conn.execute("SELECT trades FROM trade_queue_parts")
        ]
    if "error_detail" in column_names(conn, "deliveries"):
        stored_values += [
            stored for (stored,) in conn.execute(
                "SELECT error_detail FROM deliveries WHERE error_detail IS NOT NULL",
            )
        ]
    if "code_error" in column_names(conn, "trade_queue_notifiers"):
        stored_values += [
            stored for (stored,) in conn.execute(
                "SELECT code_error FROM trade_queue_notifiers WHERE code_error IS NOT NULL",
            )
        ]
    key_ids = {find_key_id(stored) for stored in stored_values}
    return {key_id for key_id in key_ids if key_id is not None}


@dataclass(frozen=True, slots=True)
class TradeQueueEncryptionResult:
    """What ``encrypt_trade_queue_of_all_owners`` did."""

    written_count: int
    # Parts that could never be read: deleted, their trades counted as lost.
    unreadable_part_count: int


def _delivery_key(row: tuple[str, str, str, str]) -> DeliveryKey:
    relay_id, delivery_id, notifier_id, replay_id = row
    return DeliveryKey(
        relay_id=RelayId(relay_id), delivery_id=delivery_id, notifier_id=notifier_id,
        replay_id=replay_id,
    )


def encrypt_trade_queue_of_all_owners(
    conn: sqlite3.Connection, keys: EncryptionKeys, *, now: int,
) -> TradeQueueEncryptionResult:
    """Bring every waiting part, error detail and code error to the current key.

    Does not commit.

    One already encrypted with it is decrypted as a check and left as it is.
    A part that cannot be read is deleted and its trades are counted as
    lost, which its owner is told about like any other loss. An error detail
    or a code error that cannot be read is dropped.

    Raises:
        UnknownKeyError: When a value names a key that is not in *keys*.
            The start checks for this before it writes anything.
    """
    written_count = 0
    unreadable_part_count = 0
    for row_id, owner_id, *key_columns, part_number, trade_count, part_bytes, stored in (
        conn.execute(
            "SELECT rowid, owner_id, relay_id, delivery_id, notifier_id, replay_id,"
            "  part_number, trade_count, stored_bytes, trades FROM trade_queue_parts",
        ).fetchall()
    ):
        key = _delivery_key((key_columns[0], key_columns[1], key_columns[2], key_columns[3]))
        try:
            encrypted = to_current_key(stored, part_place(OwnerId(owner_id), key, part_number), keys)
        except DamagedValueError:
            conn.execute("DELETE FROM trade_queue_parts WHERE rowid = ?", (row_id,))
            conn.execute(
                "UPDATE deliveries SET lost_trade_count = lost_trade_count + ?,"
                "  stored_bytes = MAX(stored_bytes - ?, 0), last_error = ?, updated_at = ?"
                " WHERE owner_id = ? AND relay_id = ? AND delivery_id = ?"
                "  AND notifier_id = ? AND replay_id = ? AND state = 'waiting'",
                (trade_count, part_bytes, UNREADABLE_ERROR, now, owner_id, *key_columns),
            )
            unreadable_part_count += 1
            continue
        if encrypted != stored:
            conn.execute(
                "UPDATE trade_queue_parts SET trades = ? WHERE rowid = ?", (encrypted, row_id),
            )
            written_count += 1
    if unreadable_part_count:
        # A delivery that lost its last part this way has nothing left to write.
        conn.execute(
            "UPDATE deliveries SET state = 'failed', is_resent_by_engine = 0,"
            "  next_attempt_at = NULL, error_detail = NULL, stored_bytes = 0"
            " WHERE state = 'waiting' AND NOT EXISTS (SELECT 1 FROM trade_queue_parts AS part"
            "  WHERE part.owner_id = deliveries.owner_id"
            "   AND part.relay_id = deliveries.relay_id"
            "   AND part.delivery_id = deliveries.delivery_id"
            "   AND part.notifier_id = deliveries.notifier_id"
            "   AND part.replay_id = deliveries.replay_id)",
        )
    for row_id, owner_id, *key_columns, stored in conn.execute(
        "SELECT rowid, owner_id, relay_id, delivery_id, notifier_id, replay_id, error_detail"
        " FROM deliveries WHERE error_detail IS NOT NULL",
    ).fetchall():
        key = _delivery_key((key_columns[0], key_columns[1], key_columns[2], key_columns[3]))
        encrypted_detail: str | None
        try:
            encrypted_detail = to_current_key(
                stored, error_detail_place(OwnerId(owner_id), key), keys,
            )
        except DamagedValueError:
            encrypted_detail = None
        if encrypted_detail != stored:
            conn.execute(
                "UPDATE deliveries SET error_detail = ? WHERE rowid = ?",
                (encrypted_detail, row_id),
            )
            written_count += 1
    for row_id, owner_id, notifier_id, stored in conn.execute(
        "SELECT rowid, owner_id, notifier_id, code_error FROM trade_queue_notifiers"
        " WHERE code_error IS NOT NULL",
    ).fetchall():
        encrypted_error: str | None
        try:
            encrypted_error = to_current_key(
                stored, code_error_place(OwnerId(owner_id), notifier_id), keys,
            )
        except DamagedValueError:
            encrypted_error = None
        if encrypted_error != stored:
            conn.execute(
                "UPDATE trade_queue_notifiers SET code_error = ?,"
                "  code_error_at = CASE WHEN ? IS NULL THEN NULL ELSE code_error_at END"
                " WHERE rowid = ?",
                (encrypted_error, encrypted_error, row_id),
            )
            written_count += 1
    return TradeQueueEncryptionResult(written_count, unreadable_part_count)
