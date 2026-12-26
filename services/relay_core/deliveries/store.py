"""Deliveries db — SQLite persistence.

One row per payload and notifier, keyed by the payload's ``deliveryId``
and the notifier's store id. A row says what happened to that payload for
that notifier:

    delivered — the notifier accepted it.
    retrying  — it failed while another notifier succeeded. The row holds
                the payload and the delivery retry worker sends it again.
    failed    — it failed and no retry is queued. Two cases,
                told apart by ``is_resent_by_engine``:
                  0 — the relay gave up: the error was not retryable or
                      the retries ran out. The fills are marked processed,
                      so this notifier never gets the payload.
                  1 — every notifier failed. The fills stay unmarked and
                      the engine sends them again. If that re-send holds
                      the same trades it updates this row; if other fills
                      joined it, it is a new delivery and this row stays
                      as the record of a failed attempt.
    skipped   — the notifier was paused, so nothing was sent.

A ``retrying`` row also records whether ``DEBUG_WEBHOOK_PATH`` sent its
dispatch to the debug inbox (``has_debug_override``). Such a payload may
hold a made-up fill, so the retry worker never sends it to the notifier's
own destination.

The file lives next to the console db on the ``relay-config``
volume. A ``retrying`` row holds a trade payload (account data), so the
file is created owner-only.

Threading: a ``sqlite3.Connection`` is never shared across threads. Every
caller opens its own connection inside the thread that uses it (see
``connect()``) and closes it when done. Every write commits explicitly.
"""

import contextlib
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

from relay_core.relay_id import RelayId

from .settings import get_deliveries_db_path

DeliveryState = Literal["delivered", "retrying", "failed", "skipped"]
# The states a delivery that was actually sent can be in.
SentDeliveryState = Literal["delivered", "retrying", "failed"]

_STATES: tuple[DeliveryState, ...] = get_args(DeliveryState)
_SENT_STATES: tuple[SentDeliveryState, ...] = get_args(SentDeliveryState)

# Columns added by ALTER TABLE to a deliveries db created before they existed
# (name → declaration). A new column goes both here and in CREATE TABLE.
_MIGRATED_COLUMNS = {
    "is_resent_by_engine": "INTEGER NOT NULL DEFAULT 0",
    "has_debug_override": "INTEGER NOT NULL DEFAULT 0",
}

# The summary counts the deliveries the relay gave up on over this window.
RECENT_NOT_DELIVERED_WINDOW_S = 24 * 3600


@dataclass(frozen=True, slots=True)
class DeliveryKey:
    """Identifies one deliveries db row."""

    delivery_id: str
    notifier_id: str


@dataclass(frozen=True, slots=True)
class DueRetry:
    """A ``retrying`` row whose next attempt is due."""

    key: DeliveryKey
    notifier_name: str
    # The relay that sent it (the ``relay`` column).
    relay_id: RelayId
    # Retries the delivery retry worker already made (the first send is not one).
    retry_count: int
    payload_json: str
    # True when the retry was queued while DEBUG_WEBHOOK_PATH sent every
    # webhook to the debug inbox.
    has_debug_override: bool


@dataclass(frozen=True, slots=True)
class NotifierDeliveryCounts:
    """What the deliveries db holds for one notifier."""

    # The most recently updated row, skipped rows left out. None when the
    # notifier only has skipped rows.
    last_state: SentDeliveryState | None
    last_at: int | None
    retrying_count: int
    # Deliveries the relay gave up on within RECENT_NOT_DELIVERED_WINDOW_S:
    # failed rows the engine does not send again (``is_resent_by_engine`` = 0).
    recent_not_delivered_count: int


def _to_state(raw: str) -> DeliveryState:
    for state in _STATES:
        if raw == state:
            return state
    raise RuntimeError(f"Deliveries db holds an unknown state {raw!r}")


def _to_sent_state(raw: str) -> SentDeliveryState:
    for state in _SENT_STATES:
        if raw == state:
            return state
    raise RuntimeError(f"Deliveries db holds an unexpected state {raw!r} for a sent delivery")


def init_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open (or create) the deliveries db and return a connection.

    Called on every connection open, so the steady state must stay cheap:
    ``CREATE … IF NOT EXISTS`` is a no-op once the schema exists, and the
    column migrations are PRAGMA-gated and race-safe (the pattern of
    ``relay_core.dedup.init_db``).
    """
    path = Path(db_path or get_deliveries_db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create the file owner-only before SQLite opens it: a retrying row
    # holds a trade payload. SQLite gives its -wal / -shm side files the
    # main file's permissions.
    path.touch(mode=0o600, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS deliveries ("
        "  delivery_id TEXT NOT NULL,"
        "  notifier_id TEXT NOT NULL,"
        "  notifier_name TEXT NOT NULL,"
        "  relay TEXT NOT NULL,"
        "  state TEXT NOT NULL,"
        "  attempts INTEGER NOT NULL,"
        "  retry_count INTEGER NOT NULL,"
        "  is_resent_by_engine INTEGER NOT NULL,"
        "  has_debug_override INTEGER NOT NULL,"
        "  last_error TEXT,"
        "  payload TEXT,"
        "  created_at INTEGER NOT NULL,"
        "  updated_at INTEGER NOT NULL,"
        "  next_attempt_at INTEGER,"
        "  PRIMARY KEY (delivery_id, notifier_id)"
        ")"
    )
    # Columns added after the table first existed. Gated behind a read-only
    # PRAGMA so the steady state does no DDL, and race-safe: another
    # connection may add the column between the check and the ALTER.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(deliveries)")}
    for name, declaration in _MIGRATED_COLUMNS.items():
        if name not in columns:
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute(f"ALTER TABLE deliveries ADD COLUMN {name} {declaration}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS deliveries_by_state"
        " ON deliveries (state, next_attempt_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS deliveries_by_notifier"
        " ON deliveries (notifier_id, updated_at)"
    )
    conn.commit()
    return conn


@contextlib.contextmanager
def connect(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Open a connection for the current thread and close it afterwards."""
    conn = init_db(db_path)
    try:
        yield conn
    finally:
        conn.close()


# ── Written while a payload is dispatched ────────────────────────────


def get_delivery_states(
    conn: sqlite3.Connection, delivery_id: str,
) -> dict[str, DeliveryState]:
    """Return ``{notifier_id: state}`` for every row of one delivery."""
    cursor = conn.execute(
        "SELECT notifier_id, state FROM deliveries WHERE delivery_id = ?",
        (delivery_id,),
    )
    return {notifier_id: _to_state(state) for notifier_id, state in cursor}


def record_skipped(
    conn: sqlite3.Connection,
    key: DeliveryKey,
    *,
    notifier_name: str,
    relay_id: RelayId,
    now: int,
) -> None:
    """Record that a paused notifier was not sent this delivery.

    Leaves an existing row alone: a delivery the notifier already received
    (or failed) before it was paused keeps that outcome.
    """
    conn.execute(
        "INSERT OR IGNORE INTO deliveries (delivery_id, notifier_id, notifier_name,"
        " relay, state, attempts, retry_count, is_resent_by_engine, has_debug_override,"
        " created_at, updated_at)"
        " VALUES (?, ?, ?, ?, 'skipped', 0, 0, 0, 0, ?, ?)",
        (key.delivery_id, key.notifier_id, notifier_name, relay_id, now, now),
    )
    conn.commit()


def record_send_outcome(
    conn: sqlite3.Connection,
    key: DeliveryKey,
    *,
    notifier_name: str,
    relay_id: RelayId,
    state: SentDeliveryState,
    attempts: int,
    error: str | None,
    now: int,
    payload_json: str | None = None,
    next_attempt_at: int | None = None,
    is_resent_by_engine: bool = False,
    has_debug_override: bool = False,
) -> None:
    """Record the outcome of the sends an engine dispatch just made.

    A row that already exists (the engine sent the same delivery before)
    is updated: its attempts add up and it starts a fresh retry schedule.
    ``payload_json`` and ``next_attempt_at`` are required for ``retrying``
    and must be omitted otherwise. ``is_resent_by_engine`` is for ``failed``
    only: True when every notifier failed, so the fills stay unmarked and
    the engine sends them again. ``has_debug_override`` is for ``retrying``
    only: True when the dispatch went to the debug inbox
    (``DEBUG_WEBHOOK_PATH``).
    """
    if (state == "retrying") != (payload_json is not None and next_attempt_at is not None):
        raise RuntimeError(
            "A retrying delivery needs its payload and next attempt time; "
            "no other state may carry them"
        )
    if is_resent_by_engine and state != "failed":
        raise RuntimeError("Only a failed delivery can be left to the engine to send again")
    if has_debug_override and state != "retrying":
        raise RuntimeError("Only a retrying delivery records the debug override")
    conn.execute(
        "INSERT INTO deliveries (delivery_id, notifier_id, notifier_name, relay,"
        " state, attempts, retry_count, is_resent_by_engine, has_debug_override, last_error,"
        " payload, created_at, updated_at, next_attempt_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (delivery_id, notifier_id) DO UPDATE SET"
        "  notifier_name = excluded.notifier_name,"
        "  state = excluded.state,"
        "  attempts = deliveries.attempts + excluded.attempts,"
        "  retry_count = 0,"
        "  is_resent_by_engine = excluded.is_resent_by_engine,"
        "  has_debug_override = excluded.has_debug_override,"
        "  last_error = excluded.last_error,"
        "  payload = excluded.payload,"
        "  updated_at = excluded.updated_at,"
        "  next_attempt_at = excluded.next_attempt_at",
        (
            key.delivery_id, key.notifier_id, notifier_name, relay_id, state,
            attempts, int(is_resent_by_engine), int(has_debug_override), error,
            payload_json, now, now, next_attempt_at,
        ),
    )
    conn.commit()


# ── Read and written by the retry worker ─────────────────────────────


def list_due_retries(conn: sqlite3.Connection, now: int) -> list[DueRetry]:
    """Return the ``retrying`` rows whose next attempt is due, oldest first."""
    cursor = conn.execute(
        "SELECT delivery_id, notifier_id, notifier_name, relay, retry_count, payload,"
        "  has_debug_override"
        " FROM deliveries"
        " WHERE state = 'retrying' AND next_attempt_at <= ? AND payload IS NOT NULL"
        " ORDER BY created_at, rowid",
        (now,),
    )
    return [
        DueRetry(
            key=DeliveryKey(delivery_id=delivery_id, notifier_id=notifier_id),
            notifier_name=notifier_name,
            relay_id=RelayId(relay),
            retry_count=retry_count,
            payload_json=payload,
            has_debug_override=bool(has_debug_override),
        )
        for (
            delivery_id, notifier_id, notifier_name, relay, retry_count, payload,
            has_debug_override,
        ) in cursor
    ]


def record_retry_outcome(
    conn: sqlite3.Connection,
    key: DeliveryKey,
    *,
    state: DeliveryState,
    was_sent: bool,
    error: str | None,
    now: int,
    next_attempt_at: int | None = None,
) -> bool:
    """Record what the retry worker did with one ``retrying`` row.

    ``was_sent`` is False when the worker resolved the row without sending:
    the notifier was paused, moved out of the relay's scope or deleted, or
    the row was queued for the debug inbox, which is now off. The payload
    is dropped as soon as the row leaves ``retrying``. Returns False when
    the row is no longer ``retrying`` — an engine dispatch updated it
    meanwhile — and nothing was written.
    """
    if (state == "retrying") != (next_attempt_at is not None):
        raise RuntimeError(
            "A retrying delivery needs its next attempt time; no other state may carry one"
        )
    sent = int(was_sent)
    cursor = conn.execute(
        "UPDATE deliveries SET"
        "  state = ?,"
        "  attempts = attempts + ?,"
        "  retry_count = retry_count + ?,"
        "  last_error = COALESCE(?, last_error),"
        "  payload = CASE WHEN ? = 'retrying' THEN payload ELSE NULL END,"
        "  updated_at = ?,"
        "  next_attempt_at = ?"
        " WHERE delivery_id = ? AND notifier_id = ? AND state = 'retrying'",
        (
            state, sent, sent, error, state, now, next_attempt_at,
            key.delivery_id, key.notifier_id,
        ),
    )
    conn.commit()
    return cursor.rowcount > 0


# ── Read by the console ──────────────────────────────────────────────


def count_deliveries_by_notifier(
    conn: sqlite3.Connection, now: int,
) -> dict[str, NotifierDeliveryCounts]:
    """Summarise the deliveries db per notifier id.

    A notifier with no row at all is absent from the result.
    """
    counts = {
        notifier_id: (retrying or 0, recent_not_delivered or 0)
        for notifier_id, retrying, recent_not_delivered in conn.execute(
            "SELECT notifier_id,"
            "  SUM(state = 'retrying'),"
            "  SUM(state = 'failed' AND is_resent_by_engine = 0 AND updated_at >= ?)"
            " FROM deliveries GROUP BY notifier_id",
            (now - RECENT_NOT_DELIVERED_WINDOW_S,),
        )
    }
    # With a single MAX() aggregate, SQLite takes the other selected
    # columns from the row that holds the maximum.
    latest = {
        notifier_id: (_to_sent_state(state), updated_at)
        for notifier_id, state, updated_at in conn.execute(
            "SELECT notifier_id, state, MAX(updated_at) FROM deliveries"
            " WHERE state != 'skipped' GROUP BY notifier_id"
        )
    }
    summary: dict[str, NotifierDeliveryCounts] = {}
    for notifier_id, (retrying_count, recent_not_delivered_count) in counts.items():
        last_state, last_at = latest.get(notifier_id, (None, None))
        summary[notifier_id] = NotifierDeliveryCounts(
            last_state=last_state,
            last_at=last_at,
            retrying_count=retrying_count,
            recent_not_delivered_count=recent_not_delivered_count,
        )
    return summary


# ── Retention ────────────────────────────────────────────────────────


def prune(conn: sqlite3.Connection, *, days: int, now: int) -> int:
    """Delete rows not updated for *days*. Returns how many were deleted.

    A ``retrying`` row is never deleted: it still owes a delivery, and it
    becomes ``delivered`` or ``failed`` first.
    """
    cursor = conn.execute(
        "DELETE FROM deliveries WHERE updated_at < ? AND state != 'retrying'",
        (now - days * 86400,),
    )
    conn.commit()
    return cursor.rowcount
