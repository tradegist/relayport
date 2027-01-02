"""Deliveries db — SQLite persistence of what one owner's relays sent.

This module opens the file and holds the ``deliveries`` table. The tables
of the latest trades are in ``latest_trades.py``, and those of the trade
queue in ``trade_queue/``.

``deliveries`` has one row per payload, relay and notifier, keyed by the owner, the relay
that sent it, the payload's ``deliveryId`` and the notifier's store id.
The relay is part of the key because ``deliveryId`` is not: two relays on
one broker account send the same trades under the same ``deliveryId``,
and each has its own row. The last part of the key, ``replay_id``, is empty
except for two kinds of rows, which never meet that of the delivery itself:
those a replay adds to the trade queue, and those of the trades that direct
sends gave up. A row says
what happened to that payload for that notifier:

    delivered — the notifier accepted it.
    waiting   — its trades are in the trade queue (``trade_queue/``), which
                writes them in parts. The row counts the trades that were
                written and those that were lost, and says until when the
                others are kept.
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

Rows are read and written through ``OwnedDeliveries``, which is bound to
one owner and puts that owner in every statement. The two jobs that go
through every owner's rows (finding the due retries, pruning) are in
``all_owners.py``.

The file lives next to the console db on the ``relay-config`` volume and
carries a schema version (see ``relay_core.versioned_db``): a file with
another version is refused. A new column or index means a new
``SCHEMA_VERSION``. A ``retrying`` row holds a trade payload (account
data): it is stored encrypted, and the file is created owner-only.

Threading: a ``sqlite3.Connection`` is never shared across threads. Every
caller gets one with ``connect()`` inside the thread that uses it. The steps
of one piece of work in one thread can use the same one
(``share_deliveries_connection``). Every write commits explicitly.
"""

import sqlite3
from collections import Counter
from collections.abc import Collection
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.loaded_key import get_loaded_key
from relay_core.encryption.stored_value import StoredValuePlace, decrypt_value, encrypt_value
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import (
    VersionedDbConnections,
    open_versioned_db,
    write_transaction,
)

from .latest_trades import create_latest_trades_schema
from .settings import get_deliveries_db_path
from .trade_queue.schema import TRADE_QUEUE_TABLES, create_trade_queue_schema

DeliveryState = Literal["delivered", "retrying", "waiting", "failed", "skipped"]
# The states a delivery that was actually sent can be in.
SentDeliveryState = Literal["delivered", "retrying", "failed"]

_STATES: tuple[DeliveryState, ...] = get_args(DeliveryState)
_SENT_STATES: tuple[SentDeliveryState, ...] = get_args(SentDeliveryState)

SCHEMA_VERSION = 10

FILE_DESCRIPTION = "The deliveries db"

# The waiting deliveries of each notifier, in the order in which they are due.
WAITING_BY_NEXT_ATTEMPT_INDEX = "deliveries_waiting_by_next_attempt"

# Tables whose rows belong to a user: each has an ``owner_id`` column and is
# read and written through ``OwnedDeliveries``, ``OwnedLatestTrades`` or the
# owner-bound classes of the trade queue. The file has no other table.
OWNED_TABLES = frozenset(
    {"deliveries", "latest_trades", "latest_trade_settings"} | TRADE_QUEUE_TABLES
)

# Which rows say how a delivery went: every one but those of a paused notifier,
# and those that wait and were not tried yet. SQLite takes the index
# ``deliveries_sent_by_notifier`` only for a statement that repeats its
# condition word for word, so each of them is built with this text.
WAS_TRIED_CONDITION = "state != 'skipped' AND NOT (state = 'waiting' AND failure_count = 0)"

# The summary counts the deliveries the relay gave up on over this window.
RECENT_NOT_DELIVERED_WINDOW_S = 24 * 3600


@dataclass(frozen=True, slots=True)
class DeliveryKey:
    """Identifies one of an owner's deliveries db rows."""

    # The relay that sent the payload.
    relay_id: RelayId
    delivery_id: str
    notifier_id: str
    # Empty, except for the rows a replay added to the trade queue and those of
    # the trades that direct sends gave up.
    replay_id: str = ""


@dataclass(frozen=True, slots=True)
class NotifierDeliveryCounts:
    """What the deliveries db holds for one notifier."""

    # The most recently updated row, skipped rows left out. None when the
    # notifier only has skipped rows.
    last_state: SentDeliveryState | None
    last_at: int | None
    # ``retrying`` rows, and ``waiting`` ones that failed at least once.
    retrying_count: int
    # Deliveries the relay gave up on within RECENT_NOT_DELIVERED_WINDOW_S:
    # failed rows the engine does not send again (``is_resent_by_engine`` = 0).
    recent_not_delivered_count: int


def payload_place(owner_id: OwnerId, key: DeliveryKey) -> StoredValuePlace:
    """Where the payload of one delivery is stored."""
    return StoredValuePlace(
        table="deliveries", column="payload", owner_id=owner_id,
        row_key=(key.relay_id, key.delivery_id, key.notifier_id),
    )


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


def create_schema(conn: sqlite3.Connection) -> None:
    """Create every table and index that is missing. Does not commit."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS deliveries ("
        "  owner_id TEXT NOT NULL,"
        "  relay_id TEXT NOT NULL,"
        "  delivery_id TEXT NOT NULL,"
        "  notifier_id TEXT NOT NULL,"
        "  notifier_name TEXT NOT NULL,"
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
        "  replay_id TEXT NOT NULL DEFAULT '',"
        # The rest is for the rows of the trade queue.
        "  trade_count INTEGER NOT NULL DEFAULT 0,"
        "  written_trade_count INTEGER NOT NULL DEFAULT 0,"
        "  lost_trade_count INTEGER NOT NULL DEFAULT 0,"
        "  stored_bytes INTEGER NOT NULL DEFAULT 0,"
        "  queued_at INTEGER,"
        "  keep_until INTEGER,"
        "  failure_count INTEGER NOT NULL DEFAULT 0,"
        "  is_loss_reported INTEGER NOT NULL DEFAULT 0,"
        "  error_detail TEXT,"
        "  PRIMARY KEY (owner_id, relay_id, delivery_id, notifier_id, replay_id)"
        ")"
    )
    # For the retry worker, which looks for due rows of every owner.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS deliveries_by_state"
        " ON deliveries (state, next_attempt_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS deliveries_by_notifier"
        " ON deliveries (owner_id, notifier_id, updated_at)"
    )
    # For the trade queue, which goes through one notifier's waiting rows.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS deliveries_waiting"
        " ON deliveries (owner_id, notifier_id, queued_at) WHERE state = 'waiting'"
    )
    # For the trade queue's worker, which asks again and again which notifiers
    # have a delivery that is due: the first one of each notifier answers, so
    # it is found without going through the others that wait.
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS {WAITING_BY_NEXT_ATTEMPT_INDEX}"
        " ON deliveries (owner_id, notifier_id, next_attempt_at, keep_until)"
        " WHERE state = 'waiting'"
    )
    # For the last delivery of a notifier, which a paused one has behind a
    # skipped row per delivery since.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS deliveries_sent_by_notifier"
        f" ON deliveries (owner_id, notifier_id, updated_at) WHERE {WAS_TRIED_CONDITION}"
    )
    create_latest_trades_schema(conn)
    create_trade_queue_schema(conn)


def init_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open (or create) the deliveries db and return a connection.

    Called on every connection open: the steady state is one read of the
    file's schema version.

    Raises:
        SchemaVersionError: When the file has another schema version.
    """
    return open_versioned_db(
        Path(db_path or get_deliveries_db_path()),
        schema_version=SCHEMA_VERSION,
        create_schema=create_schema,
        file_description=FILE_DESCRIPTION,
    )


_CONNECTIONS = VersionedDbConnections(init_db, get_deliveries_db_path)


def connect(db_path: str | None = None) -> AbstractContextManager[sqlite3.Connection]:
    """Give the current thread a connection for the length of a ``with`` block.

    One of its own, closed at the end of the block, or the one the thread
    shares (see ``share_deliveries_connection``).
    """
    return _CONNECTIONS.connect(db_path)


def share_deliveries_connection() -> AbstractContextManager[None]:
    """Have every ``connect()`` of this thread use one connection during a ``with`` block.

    Only for blocking code, never around an ``await``: see
    ``VersionedDbConnections.share_in_thread``.
    """
    return _CONNECTIONS.share_in_thread()


class OwnedDeliveries:
    """The delivery rows of one owner.

    Every statement names ``owner_id``, bound to the owner given here.
    A caller cannot reach another owner's rows through it, whatever relay,
    delivery or notifier id it passes.

    A payload is encrypted when it is written and decrypted when it is
    read, with the key loaded at startup.
    """

    def __init__(self, conn: sqlite3.Connection, owner_id: OwnerId) -> None:
        self._conn = conn
        self._owner_id = owner_id
        self._key = get_loaded_key()

    # ── Written while a payload is dispatched ────────────────────────

    def get_delivery_states(
        self, relay_id: RelayId, delivery_id: str,
    ) -> dict[str, DeliveryState]:
        """Return ``{notifier_id: state}`` for every row of one relay's delivery.

        Without the rows that have a ``replay_id``.
        """
        cursor = self._conn.execute(
            "SELECT notifier_id, state FROM deliveries"
            " WHERE owner_id = ? AND relay_id = ? AND delivery_id = ? AND replay_id = ''",
            (self._owner_id, relay_id, delivery_id),
        )
        return {notifier_id: _to_state(state) for notifier_id, state in cursor}

    def record_skipped(
        self, key: DeliveryKey, *, notifier_name: str, now: int,
    ) -> None:
        """Record that a paused notifier was not sent this delivery.

        Leaves an existing row alone: a delivery the notifier already received
        (or failed) before it was paused keeps that outcome.
        """
        with write_transaction(self._conn):
            self._conn.execute(
                "INSERT OR IGNORE INTO deliveries (owner_id, relay_id, delivery_id,"
                " notifier_id, notifier_name, state, attempts, retry_count,"
                " is_resent_by_engine, has_debug_override, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, 'skipped', 0, 0, 0, 0, ?, ?)",
                (
                    self._owner_id, key.relay_id, key.delivery_id, key.notifier_id,
                    notifier_name, now, now,
                ),
            )

    def record_send_outcome(
        self,
        key: DeliveryKey,
        *,
        notifier_name: str,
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
        A row of the trade queue (``queued_at`` is set: its trades wait, or
        the queue wrote them or gave them up) is left as it is, and nothing
        is written: only the queue says what became of it.
        ``payload_json`` and ``next_attempt_at`` are required for ``retrying``
        and must be omitted otherwise. ``is_resent_by_engine`` is for ``failed``
        only: True when every notifier failed, so the fills stay unmarked and
        the engine sends them again. ``has_debug_override`` is for ``retrying``
        only: True when the dispatch went to the debug inbox
        (``DEBUG_WEBHOOK_PATH``).

        Raises:
            StoredValueError: When the payload cannot be encrypted. Nothing
                was written.
            RuntimeError: When a ``retrying`` outcome is recorded for a row
                of the trade queue. Nothing was written.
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
        stored_payload = None if payload_json is None else encrypt_value(
            payload_json, payload_place(self._owner_id, key), self._key,
        )
        with write_transaction(self._conn):
            cursor = self._conn.execute(
                "INSERT INTO deliveries (owner_id, relay_id, delivery_id, notifier_id,"
                " notifier_name, state, attempts, retry_count, is_resent_by_engine,"
                " has_debug_override, last_error, payload, created_at, updated_at,"
                " next_attempt_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (owner_id, relay_id, delivery_id, notifier_id, replay_id)"
                " DO UPDATE SET"
                "  notifier_name = excluded.notifier_name,"
                "  state = excluded.state,"
                "  attempts = deliveries.attempts + excluded.attempts,"
                "  retry_count = 0,"
                "  is_resent_by_engine = excluded.is_resent_by_engine,"
                "  has_debug_override = excluded.has_debug_override,"
                "  last_error = excluded.last_error,"
                "  payload = excluded.payload,"
                "  updated_at = excluded.updated_at,"
                "  next_attempt_at = excluded.next_attempt_at"
                " WHERE deliveries.queued_at IS NULL",
                (
                    self._owner_id, key.relay_id, key.delivery_id, key.notifier_id,
                    notifier_name, state, attempts, int(is_resent_by_engine),
                    int(has_debug_override), error, stored_payload, now, now, next_attempt_at,
                ),
            )
            if state == "retrying" and cursor.rowcount == 0:
                # A retry that is not stored must never look as if it were.
                raise RuntimeError(
                    f"Delivery {key.delivery_id}: a retry cannot be recorded for notifier "
                    f"{key.notifier_id}, whose row belongs to the trade queue"
                )

    # ── Read and written by the retry worker ─────────────────────────

    def get_retry_payload(self, key: DeliveryKey) -> str | None:
        """Return the payload that a ``retrying`` row owes, decrypted.

        None when there is no such row, or when it left ``retrying``.

        Raises:
            DamagedValueError: When the stored payload can never be read.
            UnknownKeyError: When it was encrypted with a key that is not
                loaded.
        """
        row = self._conn.execute(
            "SELECT payload FROM deliveries"
            " WHERE owner_id = ? AND relay_id = ? AND delivery_id = ?"
            "  AND notifier_id = ? AND replay_id = '' AND state = 'retrying'"
            "  AND payload IS NOT NULL",
            (self._owner_id, key.relay_id, key.delivery_id, key.notifier_id),
        ).fetchone()
        if row is None:
            return None
        return decrypt_value(
            row[0], payload_place(self._owner_id, key), EncryptionKeys(self._key),
        )

    def record_retry_outcome(
        self,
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
        if state == "waiting":
            raise RuntimeError("A retry never ends as a waiting delivery")
        sent = int(was_sent)
        cursor = self._conn.execute(
            "UPDATE deliveries SET"
            "  state = ?,"
            "  attempts = attempts + ?,"
            "  retry_count = retry_count + ?,"
            "  last_error = COALESCE(?, last_error),"
            "  payload = CASE WHEN ? = 'retrying' THEN payload ELSE NULL END,"
            "  updated_at = ?,"
            "  next_attempt_at = ?"
            " WHERE owner_id = ? AND relay_id = ? AND delivery_id = ?"
            "  AND notifier_id = ? AND replay_id = '' AND state = 'retrying'",
            (
                state, sent, sent, error, state, now, next_attempt_at,
                self._owner_id, key.relay_id, key.delivery_id, key.notifier_id,
            ),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    # ── Read by the console ──────────────────────────────────────────

    def count_deliveries_by_notifier(
        self, notifier_ids: Collection[str], now: int,
    ) -> dict[str, NotifierDeliveryCounts]:
        """Summarise the owner's delivery rows of each of *notifier_ids*.

        A notifier with no row at all is absent from the result.

        An open console keeps asking for it, and the rows of a notifier grow
        with every trade: each statement visits only the rows that it counts,
        those that wait, or the notifier's rows of the last day.
        """
        retrying_counts = self._count_retrying_by_notifier()
        summary: dict[str, NotifierDeliveryCounts] = {}
        for notifier_id in notifier_ids:
            if not self._has_rows(notifier_id):
                continue
            last_state, last_at = self._find_last_outcome(notifier_id) or (None, None)
            summary[notifier_id] = NotifierDeliveryCounts(
                last_state=last_state,
                last_at=last_at,
                retrying_count=retrying_counts[notifier_id],
                recent_not_delivered_count=self._count_not_delivered(
                    notifier_id, since=now - RECENT_NOT_DELIVERED_WINDOW_S,
                ),
            )
        return summary

    def _count_retrying_by_notifier(self) -> Counter[str]:
        """Count the ``retrying`` rows, and the ``waiting`` ones that failed, per notifier id.

        Each statement names its index. Left to choose, SQLite would go through
        every row of the owner for the first one, to have them in the order of
        the ``GROUP BY``. It takes the index of the second one by itself: naming
        it keeps that so.
        """
        retrying_counts: Counter[str] = Counter()
        for statement in (
            "SELECT notifier_id, COUNT(*) FROM deliveries INDEXED BY deliveries_by_state"
            " WHERE state = 'retrying' AND owner_id = ? GROUP BY notifier_id",
            "SELECT notifier_id, COUNT(*) FROM deliveries INDEXED BY deliveries_waiting"
            " WHERE owner_id = ? AND state = 'waiting' AND failure_count > 0"
            " GROUP BY notifier_id",
        ):
            for notifier_id, count in self._conn.execute(statement, (self._owner_id,)):
                retrying_counts[notifier_id] += count
        return retrying_counts

    def _has_rows(self, notifier_id: str) -> bool:
        (has_rows,) = self._conn.execute(
            "SELECT EXISTS (SELECT 1 FROM deliveries WHERE owner_id = ? AND notifier_id = ?)",
            (self._owner_id, notifier_id),
        ).fetchone()
        return bool(has_rows)

    def _find_last_outcome(self, notifier_id: str) -> tuple[SentDeliveryState, int] | None:
        """Return the state and time of the last row that says how a delivery went.

        A waiting row that failed is shown as a retry. One that was not tried
        yet says nothing about the notifier.
        """
        row = self._conn.execute(
            "SELECT CASE state WHEN 'waiting' THEN 'retrying' ELSE state END, updated_at"
            f" FROM deliveries WHERE owner_id = ? AND notifier_id = ? AND {WAS_TRIED_CONDITION}"
            " ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (self._owner_id, notifier_id),
        ).fetchone()
        return None if row is None else (_to_sent_state(row[0]), row[1])

    def _count_not_delivered(self, notifier_id: str, *, since: int) -> int:
        """Count the deliveries that the relay gave up on for the notifier since then."""
        count: int = self._conn.execute(
            "SELECT COUNT(*) FROM deliveries"
            " WHERE owner_id = ? AND notifier_id = ? AND updated_at >= ?"
            "  AND state = 'failed' AND is_resent_by_engine = 0",
            (self._owner_id, notifier_id, since),
        ).fetchone()[0]
        return count
