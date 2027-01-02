"""The waiting trades of one owner.

``OwnedTradeQueue`` is bound to one owner and puts that owner in every
statement, like ``OwnedDeliveries``. The jobs over every owner's rows are in
``all_owners.py``.

Every method that reads before it writes takes the write lock first
(``BEGIN IMMEDIATE``): a transaction that starts with a read and then writes
fails at once when another connection wrote in between, whatever the busy
timeout. No transaction is held while anything is sent.

The steps that decide whether a trade is lost or written twice:

    queue_trades        — one transaction checks that a trade was not queued
                          before and stores it.
    begin_send          — commits "about to send" before each write. It
                          succeeds only if the delivery still waits, its time
                          is not up, nobody else began a send meanwhile and
                          the notifier was not saved or paused meanwhile.
    record_part_written — deletes the part and counts its trades, together.
"""

import json
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, get_args, overload

from pydantic import ValidationError

from relay_core.encryption.keys import EncryptionKeys
from relay_core.encryption.loaded_key import get_loaded_key
from relay_core.encryption.stored_value import (
    DamagedValueError,
    StoredValuePlace,
    decrypt_value,
    encrypt_value,
)
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import overwrite_deleted_content, write_transaction
from shared import RelayName, Trade

from ..store import WAS_TRIED_CONDITION, DeliveryKey
from .code_error import CodeErrorDetail, SavedCodeError, code_error_detail_from_json
from .limits import (
    MAX_PART_BYTES,
    MAX_PART_TRADES,
    MAX_ROWS_PER_HOUR,
    MAX_UNANSWERED_SENDS,
    SERVER_FAILURE_RETRY_DELAY_S,
    WriteLimit,
    retry_delay_s,
)
from .trade_ids import hash_trade

# SQLite takes far more variables in one statement; this keeps each short.
_HASHES_PER_STATEMENT = 500

# Why a notifier's trades are all held back. ``server`` is the host's to
# fix, and does not count against the notifier.
HoldCause = Literal["code", "destination", "server"]

# Why they wait without a failure: a limit, or the turn of a destination that
# takes one request at a time.
WaitCause = WriteLimit | Literal["turn"]

_WRITE_LIMITS: tuple[WriteLimit, ...] = get_args(WriteLimit)

# What became of a send that did not write its part (see ``PartOutcome`` in
# ``relay_core.notifier.queued_notifier``).
SendEnd = Literal["refused", "not_sent", "no_answer"]

EmailKind = Literal[
    "first_failure", "trades_not_delivered", "nearly_full", "pause_warning", "paused",
]

DELETED_NOTIFIER_ERROR = "Notifier was deleted"
NO_ANSWER_ERROR = f"{MAX_UNANSWERED_SENDS} sends in a row got no answer"

_KEY_COLUMNS = "relay_id = ? AND delivery_id = ? AND notifier_id = ? AND replay_id = ?"


def _key_values(key: DeliveryKey) -> tuple[str, str, str, str]:
    return (key.relay_id, key.delivery_id, key.notifier_id, key.replay_id)


def part_place(owner_id: OwnerId, key: DeliveryKey, part_number: int) -> StoredValuePlace:
    """Where the trades of one part are stored."""
    return StoredValuePlace(
        table="trade_queue_parts", column="trades", owner_id=owner_id,
        row_key=(*_key_values(key), str(part_number)),
    )


def error_detail_place(owner_id: OwnerId, key: DeliveryKey) -> StoredValuePlace:
    """Where the owner's detail of a delivery's last failure is stored."""
    return StoredValuePlace(
        table="deliveries", column="error_detail", owner_id=owner_id,
        row_key=_key_values(key),
    )


def code_error_place(owner_id: OwnerId, notifier_id: str) -> StoredValuePlace:
    """Where the last error of a notifier's code is stored."""
    return StoredValuePlace(
        table="trade_queue_notifiers", column="code_error", owner_id=owner_id,
        row_key=(notifier_id,),
    )


@dataclass(frozen=True, slots=True)
class QueueUsage:
    """How much of an owner's queue is in use."""

    trade_count: int
    stored_bytes: int


@dataclass(frozen=True, slots=True)
class TradesToQueue:
    """The trades of one payload for one notifier."""

    key: DeliveryKey
    notifier_name: str
    broker: RelayName
    trades: Sequence[Trade] = field(repr=False)
    keep_until: int
    # True when DEBUG_WEBHOOK_PATH sends this dispatch to the debug inbox.
    has_debug_override: bool


@dataclass(frozen=True, slots=True)
class WaitingDelivery:
    """A ``waiting`` row, without its trades."""

    key: DeliveryKey
    notifier_name: str
    has_debug_override: bool
    failure_count: int
    queued_at: int
    keep_until: int

    @property
    def keep_unsent_days(self) -> int:
        return (self.keep_until - self.queued_at) // 86400


@dataclass(frozen=True, slots=True)
class StoredPart:
    """One part of a waiting delivery, decrypted."""

    part_number: int
    unanswered_send_count: int
    broker: RelayName
    trades: list[Trade] = field(repr=False)


@dataclass(frozen=True, slots=True)
class NotifierQueueState:
    """What the queue knows about a notifier as a whole."""

    try_round: int
    held_until: int | None
    hold_cause: HoldCause | WaitCause | None
    hold_failure_count: int
    first_failure_at: int | None
    # Of any cause, also one that is not the notifier's.
    last_failure_at: int | None
    # The first and the last failure that count towards a pause (``failing_notifiers``).
    failing_since: int | None
    last_counted_failure_at: int | None
    pause_warning_due_since: int | None


_NEW_NOTIFIER_STATE = NotifierQueueState(
    try_round=0, held_until=None, hold_cause=None, hold_failure_count=0, first_failure_at=None,
    last_failure_at=None, failing_since=None, last_counted_failure_at=None,
    pause_warning_due_since=None,
)


@dataclass(frozen=True, slots=True)
class RecordedFailure:
    """What ``record_notifier_failure`` wrote."""

    # True when the notifier had not failed since its last success, except for
    # failures its owner was emailed about otherwise.
    is_first_failure: bool
    held_until: int | None


@dataclass(frozen=True, slots=True)
class LossSummary:
    """The deliveries of one notifier that ended without all their trades written."""

    delivery_count: int
    lost_trade_count: int
    # The rows it covers, to mark them as reported.
    row_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class LastProblem:
    """Why the notifier's trades are not all written, for its owner."""

    # True when only the host can fix it: ``message`` is then empty.
    is_server_problem: bool
    # Can quote the user's code or a trade.
    message: str = field(repr=False)
    at: int


@dataclass(frozen=True, slots=True)
class LimitWait:
    """The limit that a notifier's trades wait for, and until when."""

    limit: WriteLimit
    until: int


# The columns of ``trade_queue_notifiers`` that make a ``NotifierQueueState``, in the
# order of ``_to_notifier_state``.
_NOTIFIER_STATE_COLUMNS = (
    "try_round, held_until, hold_cause, hold_failure_count, first_failure_at,"
    " last_failure_at, failing_since, last_counted_failure_at, pause_warning_due_since"
)


def _to_notifier_state(values: Sequence[Any]) -> NotifierQueueState:
    (
        try_round, held_until, hold_cause, hold_failure_count, first_failure_at,
        last_failure_at, failing_since, last_counted_failure_at, pause_warning_due_since,
    ) = values
    return NotifierQueueState(
        try_round=try_round, held_until=held_until, hold_cause=_to_hold_cause(hold_cause),
        hold_failure_count=hold_failure_count, first_failure_at=first_failure_at,
        last_failure_at=last_failure_at, failing_since=failing_since,
        last_counted_failure_at=last_counted_failure_at,
        pause_warning_due_since=pause_warning_due_since,
    )


def find_server_problem_in(state: NotifierQueueState) -> LastProblem | None:
    """Return the server problem that holds back every trade of the notifier. None without one."""
    if state.hold_cause == "server" and state.last_failure_at is not None:
        return LastProblem(is_server_problem=True, message="", at=state.last_failure_at)
    return None


def find_limit_wait_in(state: NotifierQueueState, *, now: int) -> LimitWait | None:
    """Return the limit that the notifier waits for at *now*. None when it waits for none."""
    if state.held_until is None or state.held_until <= now:
        return None
    for limit in _WRITE_LIMITS:
        if state.hold_cause == limit:
            return LimitWait(limit=limit, until=state.held_until)
    return None


class UnreadablePartError(Exception):
    """The stored trades of a part cannot be read, now or ever."""


def _to_hold_cause(raw: str | None) -> HoldCause | WaitCause | None:
    if raw is None:
        return None
    for cause in get_args(HoldCause) + _WRITE_LIMITS + ("turn",):
        if raw == cause:
            known: HoldCause | WaitCause = cause
            return known
    raise RuntimeError(f"Deliveries db holds an unknown reason {raw!r} to hold a notifier back")


def _to_relay_name(raw: object) -> RelayName:
    for name in get_args(RelayName):
        if raw == name:
            relay_name: RelayName = name
            return relay_name
    raise ValueError("Not the name of a broker")


def split_trades(trades: Sequence[Trade]) -> list[list[Trade]]:
    """Return the trades of each part of *trades*, in order (see ``split_into_parts``)."""
    # The name of the broker is not counted in the size of a part.
    split: list[list[Trade]] = []
    start = 0
    for trade_count, _ in split_into_parts("", trades):
        split.append(list(trades[start:start + trade_count]))
        start += trade_count
    return split


def split_into_parts(broker: str, trades: Sequence[Trade]) -> list[tuple[int, str]]:
    """Return ``(trade count, JSON)`` for each part of *trades*, in order.

    A part has at most ``MAX_PART_TRADES`` trades and ``MAX_PART_BYTES`` of
    JSON. A single trade above that size is a part of its own.
    """
    parts: list[tuple[int, str]] = []
    current: list[str] = []
    current_bytes = 0
    for trade in trades:
        # ASCII with escapes, as the request to the user code sandbox counts it.
        trade_json = json.dumps(json.loads(trade.model_dump_json()))
        is_full = len(current) >= MAX_PART_TRADES or (
            current and current_bytes + len(trade_json) > MAX_PART_BYTES
        )
        if is_full:
            parts.append((len(current), _to_part_json(broker, current)))
            current, current_bytes = [], 0
        current.append(trade_json)
        current_bytes += len(trade_json)
    if current:
        parts.append((len(current), _to_part_json(broker, current)))
    return parts


def _to_part_json(broker: str, trades_json: list[str]) -> str:
    return f'{{"broker": {json.dumps(broker)}, "trades": [{", ".join(trades_json)}]}}'


class OwnedTradeQueue:
    """The waiting trades of one owner, and what the queue knows of their notifiers."""

    def __init__(self, conn: sqlite3.Connection, owner_id: OwnerId) -> None:
        self._conn = conn
        self._owner_id = owner_id
        self._key = get_loaded_key()
        # A part that is written, lost or ended is deleted: not left in the file.
        overwrite_deleted_content(conn)

    # ── Used by notify() ─────────────────────────────────────────────

    def get_usage(self) -> QueueUsage:
        """Return how many trades wait for this owner, and their stored size."""
        trade_count, stored_bytes = self._conn.execute(
            "SELECT COALESCE(SUM(trade_count - written_trade_count - lost_trade_count), 0),"
            "  COALESCE(SUM(stored_bytes), 0)"
            " FROM deliveries WHERE owner_id = ? AND state = 'waiting'",
            (self._owner_id,),
        ).fetchone()
        return QueueUsage(trade_count=trade_count, stored_bytes=stored_bytes)

    def count_waiting_trades(self, notifier_id: str) -> int:
        """Return how many trades wait to be written by one notifier."""
        (trade_count,) = self._conn.execute(
            "SELECT COALESCE(SUM(trade_count - written_trade_count - lost_trade_count), 0)"
            " FROM deliveries WHERE owner_id = ? AND notifier_id = ? AND state = 'waiting'",
            (self._owner_id, notifier_id),
        ).fetchone()
        return int(trade_count)

    def _find_seen_hashes(
        self, relay_id: RelayId, notifier_id: str, trade_hashes: Sequence[str],
    ) -> set[str]:
        seen: set[str] = set()
        for start in range(0, len(trade_hashes), _HASHES_PER_STATEMENT):
            chunk = trade_hashes[start:start + _HASHES_PER_STATEMENT]
            seen.update(
                trade_hash for (trade_hash,) in self._conn.execute(
                    "SELECT trade_hash FROM trade_queue_seen_trades"
                    " WHERE owner_id = ? AND relay_id = ? AND notifier_id = ?"
                    f"  AND trade_hash IN ({', '.join('?' * len(chunk))})",
                    (self._owner_id, relay_id, notifier_id, *chunk),
                ).fetchall()
            )
        return seen

    def _is_already_handled(self, key: DeliveryKey) -> bool:
        """True when this delivery must not reach the notifier again.

        Its trades wait or were written, or the relay gave up on it: queueing
        it again would write it twice, or keep it longer than its owner chose.
        """
        row = self._conn.execute(
            f"SELECT state, is_resent_by_engine FROM deliveries WHERE owner_id = ? AND {_KEY_COLUMNS}",
            (self._owner_id, *_key_values(key)),
        ).fetchone()
        if row is None:
            return False
        state, is_resent_by_engine = row
        return state in ("waiting", "delivered") or (state == "failed" and not is_resent_by_engine)

    def find_trades_not_handled(
        self, key: DeliveryKey, broker: str, trades: Sequence[Trade],
    ) -> list[Trade] | None:
        """Return the trades of a delivery that the notifier was not given yet.

        None when the delivery itself is already handled: its trades wait in
        the queue or were written, or the relay gave up on it or on the last
        of its trades. A row then says what became of them, and a dispatch
        must leave it alone. An empty list when the delivery is not, and the
        notifier was given every trade before.

        For a direct send, which stores nothing before it sends. Call it
        while holding the owner's direct-send turn: a second dispatch of the
        same trades then reads after the first one remembered them.
        """
        if self._is_already_handled(key):
            return None
        not_handled = self._drop_seen(key, broker, trades)
        if not not_handled and self._find_given_up_hashes(key, broker, trades):
            return None
        return not_handled

    def _find_unanswered_send_counts(
        self, key: DeliveryKey, trade_hashes: Sequence[str],
    ) -> dict[str, int]:
        """The direct sends without an answer of each trade that has any."""
        counts: dict[str, int] = {}
        for start in range(0, len(trade_hashes), _HASHES_PER_STATEMENT):
            chunk = trade_hashes[start:start + _HASHES_PER_STATEMENT]
            counts.update(self._conn.execute(
                "SELECT trade_hash, unanswered_send_count FROM trade_queue_direct_sends"
                " WHERE owner_id = ? AND relay_id = ? AND notifier_id = ?"
                f"  AND trade_hash IN ({', '.join('?' * len(chunk))})",
                (self._owner_id, key.relay_id, key.notifier_id, *chunk),
            ).fetchall())
        return counts

    def _find_given_up_hashes(
        self, key: DeliveryKey, broker: str, trades: Sequence[Trade],
    ) -> set[str]:
        counts = self._find_unanswered_send_counts(
            key, [hash_trade(broker, trade) for trade in trades],
        )
        return {
            trade_hash for trade_hash, count in counts.items() if count >= MAX_UNANSWERED_SENDS
        }

    def _drop_seen(self, key: DeliveryKey, broker: str, trades: Sequence[Trade]) -> list[Trade]:
        by_hash = {hash_trade(broker, trade): trade for trade in trades}
        seen = self._find_seen_hashes(key.relay_id, key.notifier_id, list(by_hash))
        return [trade for trade_hash, trade in by_hash.items() if trade_hash not in seen]

    def _remember_trades(
        self, key: DeliveryKey, broker: str, trades: Sequence[Trade], now: int,
    ) -> None:
        self._conn.executemany(
            "INSERT OR IGNORE INTO trade_queue_seen_trades"
            " (owner_id, relay_id, notifier_id, trade_hash, seen_at) VALUES (?, ?, ?, ?, ?)",
            [
                (self._owner_id, key.relay_id, key.notifier_id, hash_trade(broker, trade), now)
                for trade in trades
            ],
        )

    def give_up_unanswered_trades(
        self,
        key: DeliveryKey,
        broker: str,
        trades: Sequence[Trade],
        *,
        notifier_name: str,
        now: int,
    ) -> list[Trade]:
        """Give up those of *trades* that were sent too often. Returns the others, in order.

        That is, those with ``MAX_UNANSWERED_SENDS`` direct sends in a row
        without an answer. ``end_direct_send`` gives them up, unless the relay
        stopped after the last of the sends began: that is when some are
        found here.
        """
        with write_transaction(self._conn):
            given_up_hashes = self._find_given_up_hashes(key, broker, trades)
            if given_up_hashes:
                self._give_up_trades(
                    key, broker,
                    [trade for trade in trades if hash_trade(broker, trade) in given_up_hashes],
                    notifier_name=notifier_name, now=now,
                )
        return [trade for trade in trades if hash_trade(broker, trade) not in given_up_hashes]

    def begin_direct_send(
        self, key: DeliveryKey, broker: str, trades: Sequence[Trade], *, now: int,
    ) -> None:
        """Commit that *trades* are about to be sent directly.

        Each counts one more send without an answer until the send ends.
        """
        with write_transaction(self._conn):
            self._conn.executemany(
                "INSERT INTO trade_queue_direct_sends (owner_id, relay_id, notifier_id,"
                " trade_hash, unanswered_send_count, last_sent_at) VALUES (?, ?, ?, ?, 1, ?)"
                " ON CONFLICT (owner_id, relay_id, notifier_id, trade_hash) DO UPDATE SET"
                "  unanswered_send_count = unanswered_send_count + 1,"
                "  last_sent_at = excluded.last_sent_at",
                [
                    (*direct_send_key, now)
                    for direct_send_key in self._direct_send_keys(key, broker, trades)
                ],
            )

    def record_trades_sent_directly(
        self, key: DeliveryKey, broker: str, trades: Sequence[Trade], *, now: int,
    ) -> None:
        """Record that a direct send wrote *trades*, so that a re-send leaves them out."""
        with write_transaction(self._conn):
            self._remember_trades(key, broker, trades, now)
            self._forget_unanswered_sends(key, broker, trades)

    def end_direct_send(
        self,
        key: DeliveryKey,
        broker: str,
        trades: Sequence[Trade],
        end: SendEnd,
        *,
        notifier_name: str,
        now: int,
    ) -> int:
        """Record how a direct send that did not write *trades* ended (see ``end_send``).

        Returns how many of them are given up: ``MAX_UNANSWERED_SENDS`` in a
        row got no answer, so the destination may hold them several times.
        """
        with write_transaction(self._conn):
            if end == "refused":
                self._forget_unanswered_sends(key, broker, trades)
                return 0
            if end == "not_sent":
                self._conn.executemany(
                    "UPDATE trade_queue_direct_sends SET"
                    "  unanswered_send_count = MAX(unanswered_send_count - 1, 0)"
                    " WHERE owner_id = ? AND relay_id = ? AND notifier_id = ? AND trade_hash = ?",
                    self._direct_send_keys(key, broker, trades),
                )
                return 0
            given_up_hashes = self._find_given_up_hashes(key, broker, trades)
            given_up = [
                trade for trade in trades if hash_trade(broker, trade) in given_up_hashes
            ]
            if given_up:
                self._give_up_trades(key, broker, given_up, notifier_name=notifier_name, now=now)
            return len(given_up)

    def _direct_send_keys(
        self, key: DeliveryKey, broker: str, trades: Sequence[Trade],
    ) -> list[tuple[str, str, str, str]]:
        return [
            (self._owner_id, key.relay_id, key.notifier_id, hash_trade(broker, trade))
            for trade in trades
        ]

    def _forget_unanswered_sends(
        self, key: DeliveryKey, broker: str, trades: Sequence[Trade],
    ) -> None:
        self._conn.executemany(
            "DELETE FROM trade_queue_direct_sends"
            " WHERE owner_id = ? AND relay_id = ? AND notifier_id = ? AND trade_hash = ?",
            self._direct_send_keys(key, broker, trades),
        )

    def _give_up_trades(
        self,
        key: DeliveryKey,
        broker: str,
        trades: Sequence[Trade],
        *,
        notifier_name: str,
        now: int,
    ) -> None:
        """Record *trades* as lost. Inside a transaction.

        They get a row of their own, which their owner is told about like any
        other loss: the delivery can have other trades that are still sent,
        and those that are lost may have come under several delivery ids.
        """
        self._remember_trades(key, broker, trades, now)
        self._conn.execute(
            "INSERT INTO deliveries (owner_id, relay_id, delivery_id, notifier_id, replay_id,"
            " notifier_name, state, attempts, retry_count, is_resent_by_engine,"
            " has_debug_override, last_error, created_at, updated_at, trade_count,"
            " lost_trade_count, queued_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'failed', ?, 0, 0, 0, ?, ?, ?, ?, ?, ?)",
            (
                self._owner_id, key.relay_id, key.delivery_id, key.notifier_id,
                f"given-up-{uuid.uuid4().hex}", notifier_name, MAX_UNANSWERED_SENDS,
                NO_ANSWER_ERROR, now, now, len(trades), len(trades), now,
            ),
        )

    def queue_trades(self, entries: Sequence[TradesToQueue], *, now: int) -> dict[str, int]:
        """Store the trades of one payload for each of its queued notifiers.

        One transaction for all of them. For each notifier, the trades it
        was queued before are left out, and nothing is stored when the same
        delivery already waits, was written or was given up. A replay (its
        key has a ``replay_id``) skips both checks: it is sent again on
        purpose.

        Returns ``{notifier id: trades stored}``.

        Raises:
            sqlite3.Error: Nothing was stored, for any notifier.
            StoredValueError: The same, when a part cannot be encrypted.
        """
        queued_counts: dict[str, int] = {}
        with write_transaction(self._conn):
            for entry in entries:
                queued_counts[entry.key.notifier_id] = self._queue_one(entry, now)
        return queued_counts

    def _queue_one(self, entry: TradesToQueue, now: int) -> int:
        key = entry.key
        trades = list(entry.trades)
        is_replay = bool(key.replay_id)
        if not is_replay:
            if self._is_already_handled(key):
                return 0
            trades = self._drop_seen(key, entry.broker, trades)
        if not trades:
            return 0
        parts = split_into_parts(entry.broker, trades)
        stored_parts = [
            (
                part_number, trade_count, len(part_json),
                encrypt_value(part_json, part_place(self._owner_id, key, part_number), self._key),
            )
            for part_number, (trade_count, part_json) in enumerate(parts)
        ]
        stored_bytes = sum(part_bytes for _, _, part_bytes, _ in stored_parts)
        # A row that is there is one the engine sends again (every notifier
        # failed) or a skipped one: it starts over as a waiting delivery.
        self._conn.execute(
            "INSERT INTO deliveries (owner_id, relay_id, delivery_id, notifier_id, replay_id,"
            " notifier_name, state, attempts, retry_count, is_resent_by_engine,"
            " has_debug_override, created_at, updated_at, next_attempt_at, trade_count,"
            " stored_bytes, queued_at, keep_until)"
            " VALUES (?, ?, ?, ?, ?, ?, 'waiting', 0, 0, 0, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (owner_id, relay_id, delivery_id, notifier_id, replay_id)"
            " DO UPDATE SET"
            "  notifier_name = excluded.notifier_name, state = 'waiting',"
            "  is_resent_by_engine = 0, has_debug_override = excluded.has_debug_override,"
            "  last_error = NULL, payload = NULL, updated_at = excluded.updated_at,"
            "  next_attempt_at = excluded.next_attempt_at, trade_count = excluded.trade_count,"
            "  written_trade_count = 0, lost_trade_count = 0,"
            "  stored_bytes = excluded.stored_bytes, queued_at = excluded.queued_at,"
            "  keep_until = excluded.keep_until, failure_count = 0,"
            "  is_loss_reported = 0, error_detail = NULL",
            (
                self._owner_id, *_key_values(key), entry.notifier_name,
                int(entry.has_debug_override), now, now, now, len(trades), stored_bytes,
                now, entry.keep_until,
            ),
        )
        self._conn.execute(
            f"DELETE FROM trade_queue_parts WHERE owner_id = ? AND {_KEY_COLUMNS}",
            (self._owner_id, *_key_values(key)),
        )
        self._conn.executemany(
            "INSERT INTO trade_queue_parts (owner_id, relay_id, delivery_id, notifier_id,"
            " replay_id, part_number, trade_count, stored_bytes, unanswered_send_count, trades)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
            [
                (self._owner_id, *_key_values(key), part_number, trade_count, part_bytes, stored)
                for part_number, trade_count, part_bytes, stored in stored_parts
            ],
        )
        if not is_replay:
            self._remember_trades(key, entry.broker, trades, now)
        return len(trades)

    # ── Used by the worker ───────────────────────────────────────────

    def list_due_deliveries(
        self, notifier_id: str, *, now: int, limit: int,
    ) -> list[WaitingDelivery]:
        """Return the notifier's waiting deliveries that are due, oldest first."""
        return [
            WaitingDelivery(
                key=DeliveryKey(
                    relay_id=RelayId(relay_id), delivery_id=delivery_id,
                    notifier_id=notifier_id, replay_id=replay_id,
                ),
                notifier_name=notifier_name,
                has_debug_override=bool(has_debug_override),
                failure_count=failure_count,
                queued_at=queued_at,
                keep_until=keep_until,
            )
            for (
                relay_id, delivery_id, replay_id, notifier_name, has_debug_override,
                failure_count, queued_at, keep_until,
            ) in self._conn.execute(
                "SELECT relay_id, delivery_id, replay_id, notifier_name, has_debug_override,"
                "  failure_count, queued_at, keep_until"
                # In the order that is asked for. Without its name, SQLite
                # sorts the due rows of every owner.
                " FROM deliveries INDEXED BY deliveries_waiting"
                " WHERE owner_id = ? AND notifier_id = ? AND state = 'waiting'"
                "  AND next_attempt_at <= ? AND keep_until > ?"
                " ORDER BY queued_at, rowid LIMIT ?",
                (self._owner_id, notifier_id, now, now, limit),
            ).fetchall()
        ]

    def find_first_part_number(self, key: DeliveryKey) -> int | None:
        """Return the number of the delivery's first part that is left."""
        row = self._conn.execute(
            f"SELECT MIN(part_number) FROM trade_queue_parts WHERE owner_id = ? AND {_KEY_COLUMNS}",
            (self._owner_id, *_key_values(key)),
        ).fetchone()
        number: int | None = row[0]
        return number

    def read_part(self, key: DeliveryKey, part_number: int) -> StoredPart | None:
        """Return one part with its trades. None when it is no longer there.

        Raises:
            UnreadablePartError: When what is stored can never be read.
            UnknownKeyError: When it was encrypted with a key that is not loaded.
        """
        row = self._conn.execute(
            "SELECT unanswered_send_count, trades FROM trade_queue_parts"
            f" WHERE owner_id = ? AND {_KEY_COLUMNS} AND part_number = ?",
            (self._owner_id, *_key_values(key), part_number),
        ).fetchone()
        if row is None:
            return None
        unanswered_send_count, stored = row
        try:
            part_json = decrypt_value(
                stored, part_place(self._owner_id, key, part_number), EncryptionKeys(self._key),
            )
            content = json.loads(part_json)
            trades = [Trade.model_validate(trade) for trade in content["trades"]]
            broker = _to_relay_name(content["broker"])
        except (DamagedValueError, ValidationError, ValueError, KeyError, TypeError):
            # The cause is not chained: a validation error quotes the trade.
            raise UnreadablePartError(
                f"Part {part_number} of delivery {key.delivery_id} cannot be read"
            ) from None
        return StoredPart(
            part_number=part_number, unanswered_send_count=unanswered_send_count,
            broker=broker, trades=trades,
        )

    def begin_send(
        self,
        key: DeliveryKey,
        part_number: int,
        *,
        seen_unanswered_send_count: int,
        try_round: int,
        now: int,
    ) -> bool:
        """Commit that this part is about to be sent. False when it must not be.

        It must not when the delivery no longer waits or its time is up, when
        the part is gone, or when another send of it began since the caller
        read it. Nor when its notifier was saved or paused since the attempt
        began (*try_round* is then no longer the current one): what is ready
        was built with the notifier as it was. One statement decides, so each
        of these is either before it or after it.
        """
        cursor = self._conn.execute(
            "UPDATE trade_queue_parts SET"
            "  unanswered_send_count = unanswered_send_count + 1, sending_since = ?"
            f" WHERE owner_id = ? AND {_KEY_COLUMNS} AND part_number = ?"
            "  AND unanswered_send_count = ?"
            "  AND EXISTS (SELECT 1 FROM deliveries AS delivery"
            "   WHERE delivery.owner_id = trade_queue_parts.owner_id"
            "    AND delivery.relay_id = trade_queue_parts.relay_id"
            "    AND delivery.delivery_id = trade_queue_parts.delivery_id"
            "    AND delivery.notifier_id = trade_queue_parts.notifier_id"
            "    AND delivery.replay_id = trade_queue_parts.replay_id"
            "    AND delivery.state = 'waiting' AND delivery.keep_until > ?)"
            "  AND ? = (SELECT COALESCE(MAX(try_round), 0) FROM trade_queue_notifiers AS notifier"
            "   WHERE notifier.owner_id = trade_queue_parts.owner_id"
            "    AND notifier.notifier_id = trade_queue_parts.notifier_id)",
            (
                now, self._owner_id, *_key_values(key), part_number,
                seen_unanswered_send_count, now, try_round,
            ),
        )
        self._conn.commit()
        return cursor.rowcount == 1

    def end_send(self, key: DeliveryKey, part_number: int, end: SendEnd) -> int | None:
        """Record how a send that did not write its part ended.

        ``refused``: an answer came, so no send is unanswered any more.
        ``not_sent``: nothing left the relay, so this send is not counted.
        ``no_answer``: it stays counted.

        Returns the sends of the part in a row that got no answer, or None
        when the part is gone.
        """
        count_sql = {
            "refused": "0",
            "not_sent": "MAX(unanswered_send_count - 1, 0)",
            "no_answer": "unanswered_send_count",
        }[end]
        with write_transaction(self._conn):
            self._conn.execute(
                "UPDATE trade_queue_parts SET"
                f"  unanswered_send_count = {count_sql}, sending_since = NULL"
                f" WHERE owner_id = ? AND {_KEY_COLUMNS} AND part_number = ?",
                (self._owner_id, *_key_values(key), part_number),
            )
            row = self._conn.execute(
                "SELECT unanswered_send_count FROM trade_queue_parts"
                f" WHERE owner_id = ? AND {_KEY_COLUMNS} AND part_number = ?",
                (self._owner_id, *_key_values(key), part_number),
            ).fetchone()
        count: int | None = None if row is None else row[0]
        return count

    def record_part_written(self, key: DeliveryKey, part_number: int, *, now: int) -> bool:
        """Delete a part that was written and count its trades, in one transaction.

        The delivery becomes ``delivered`` with its last part, or ``failed``
        when an earlier part was lost. Its notifier is not failing any more,
        in the same transaction, so that it is not paused in between; a part
        that went to the debug inbox says nothing about that. Returns False
        when the part was no longer there: nothing was written then.
        """
        return self._end_part(key, part_number, is_written=True, error=None, now=now)

    def record_part_lost(
        self, key: DeliveryKey, part_number: int, *, error: str, now: int,
    ) -> bool:
        """Delete a part that is given up and count its trades as lost.

        The other parts of the delivery go on. With its last part the
        delivery becomes ``failed``. Returns False when the part was no
        longer there.
        """
        return self._end_part(key, part_number, is_written=False, error=error, now=now)

    def _end_part(
        self, key: DeliveryKey, part_number: int, *, is_written: bool, error: str | None, now: int,
    ) -> bool:
        with write_transaction(self._conn):
            row = self._conn.execute(
                "SELECT trade_count, stored_bytes FROM trade_queue_parts"
                f" WHERE owner_id = ? AND {_KEY_COLUMNS} AND part_number = ?",
                (self._owner_id, *_key_values(key), part_number),
            ).fetchone()
            if row is None:
                return False
            trade_count, part_bytes = row
            deleted = self._conn.execute(
                "DELETE FROM trade_queue_parts"
                f" WHERE owner_id = ? AND {_KEY_COLUMNS} AND part_number = ?",
                (self._owner_id, *_key_values(key), part_number),
            ).rowcount
            counted = self._conn.execute(
                "UPDATE deliveries SET"
                "  written_trade_count = written_trade_count + ?,"
                "  lost_trade_count = lost_trade_count + ?,"
                "  stored_bytes = MAX(stored_bytes - ?, 0),"
                "  attempts = attempts + ?,"
                "  last_error = COALESCE(?, last_error),"
                "  updated_at = ?"
                f" WHERE owner_id = ? AND {_KEY_COLUMNS} AND state = 'waiting'",
                (
                    trade_count if is_written else 0, 0 if is_written else trade_count,
                    part_bytes, int(is_written), error, now,
                    self._owner_id, *_key_values(key),
                ),
            ).rowcount
            if deleted != 1 or counted != 1:
                raise RuntimeError(
                    f"Delivery {key.delivery_id}: part {part_number} and its delivery row "
                    "do not match — nothing was recorded"
                )
            if is_written and not self._has_debug_override(key):
                self._forget_failing(key.notifier_id)
            self._finish_if_no_part_is_left(key, now)
            if is_written:
                self._forget_code_error_once_solved(key.notifier_id)
        return True

    def _has_debug_override(self, key: DeliveryKey) -> bool:
        row = self._conn.execute(
            f"SELECT has_debug_override FROM deliveries WHERE owner_id = ? AND {_KEY_COLUMNS}",
            (self._owner_id, *_key_values(key)),
        ).fetchone()
        return row is not None and bool(row[0])

    def _finish_if_no_part_is_left(self, key: DeliveryKey, now: int) -> None:
        self._conn.execute(
            "UPDATE deliveries SET"
            "  state = CASE WHEN lost_trade_count > 0 THEN 'failed' ELSE 'delivered' END,"
            "  last_error = CASE WHEN lost_trade_count > 0 THEN last_error ELSE NULL END,"
            "  error_detail = NULL, is_resent_by_engine = 0, next_attempt_at = NULL,"
            "  stored_bytes = 0, updated_at = ?"
            f" WHERE owner_id = ? AND {_KEY_COLUMNS} AND state = 'waiting'"
            "  AND NOT EXISTS (SELECT 1 FROM trade_queue_parts AS part"
            "   WHERE part.owner_id = deliveries.owner_id"
            "    AND part.relay_id = deliveries.relay_id"
            "    AND part.delivery_id = deliveries.delivery_id"
            "    AND part.notifier_id = deliveries.notifier_id"
            "    AND part.replay_id = deliveries.replay_id)",
            (now, self._owner_id, *_key_values(key)),
        )

    def record_failure(
        self,
        key: DeliveryKey,
        *,
        error: str,
        owner_detail: str,
        next_attempt_at: int | None,
        try_round: int,
        now: int,
    ) -> None:
        """Record that an attempt to write a waiting delivery failed.

        *next_attempt_at* is when it is tried again, None to leave that as
        it is (its notifier is held back as a whole). It is not applied when
        the owner saved the notifier since the attempt began (*try_round* is
        then no longer the current one): the save asked for a try at once.

        Raises:
            StoredValueError: When *owner_detail* cannot be encrypted.
        """
        stored_detail = None if not owner_detail else encrypt_value(
            owner_detail, error_detail_place(self._owner_id, key), self._key,
        )
        with write_transaction(self._conn):
            self._conn.execute(
                "UPDATE deliveries SET"
                "  failure_count = failure_count + 1, attempts = attempts + 1,"
                "  last_error = ?, error_detail = ?, updated_at = ?,"
                "  next_attempt_at = CASE WHEN ? IS NOT NULL AND ? = ("
                "    SELECT COALESCE(MAX(try_round), 0) FROM trade_queue_notifiers"
                "    WHERE owner_id = deliveries.owner_id"
                "     AND notifier_id = deliveries.notifier_id"
                "   ) THEN ? ELSE next_attempt_at END"
                f" WHERE owner_id = ? AND {_KEY_COLUMNS} AND state = 'waiting'",
                (
                    error, stored_detail, now, next_attempt_at, try_round, next_attempt_at,
                    self._owner_id, *_key_values(key),
                ),
            )

    def record_code_error(
        self, notifier_id: str, detail: CodeErrorDetail, *, try_round: int, now: int,
    ) -> None:
        """Keep *detail* as the last error of the notifier's code, in place of the one before.

        Only for a notifier whose owner wants it saved. Not applied when the
        owner saved the notifier since the attempt began (see
        ``record_notifier_failure``): they may just have turned that off.

        Raises:
            StoredValueError: When it cannot be encrypted.
        """
        stored = encrypt_value(
            detail.to_json(), code_error_place(self._owner_id, notifier_id), self._key,
        )
        with write_transaction(self._conn):
            self._create_notifier_state_if_missing(notifier_id)
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET code_error = ?, code_error_at = ?"
                " WHERE owner_id = ? AND notifier_id = ? AND try_round = ?",
                (stored, now, self._owner_id, notifier_id, try_round),
            )

    def find_code_error(self, notifier_id: str) -> SavedCodeError | None:
        """Return the last error of the notifier's code, decrypted. None when none is kept.

        Raises:
            StoredValueError: When what is stored cannot be read.
        """
        row = self._conn.execute(
            "SELECT code_error, code_error_at FROM trade_queue_notifiers"
            " WHERE owner_id = ? AND notifier_id = ? AND code_error IS NOT NULL",
            (self._owner_id, notifier_id),
        ).fetchone()
        if row is None:
            return None
        stored, failed_at = row
        return self._to_saved_code_error(notifier_id, stored, failed_at)

    def _to_saved_code_error(self, notifier_id: str, stored: str, failed_at: int) -> SavedCodeError:
        detail_json = decrypt_value(
            stored, code_error_place(self._owner_id, notifier_id), EncryptionKeys(self._key),
        )
        try:
            return SavedCodeError(code_error_detail_from_json(detail_json), at=failed_at)
        except ValidationError:
            # Without the cause: it can quote the code or a trade.
            raise DamagedValueError("A stored code error is not valid") from None

    def forget_code_error(self, notifier_id: str) -> None:
        """Delete the last error of the notifier's code. Writes only when one is kept."""
        if self._conn.execute(
            "SELECT 1 FROM trade_queue_notifiers"
            " WHERE owner_id = ? AND notifier_id = ? AND code_error IS NOT NULL",
            (self._owner_id, notifier_id),
        ).fetchone() is None:
            return
        with write_transaction(self._conn):
            self._forget_code_error(notifier_id)

    def _forget_code_error(self, notifier_id: str) -> None:
        self._conn.execute(
            "UPDATE trade_queue_notifiers SET code_error = NULL, code_error_at = NULL"
            " WHERE owner_id = ? AND notifier_id = ? AND code_error IS NOT NULL",
            (self._owner_id, notifier_id),
        )

    def forget_code_error_before(self, notifier_id: str, turned_on_at: int) -> None:
        """Delete the last error of the notifier's code when it is from before *turned_on_at*.

        For when ``try_at_once`` could not record that the notifier was turned
        on, whether it counts as failing or not. Writes only when there is one
        to delete.
        """
        is_from_before = "owner_id = ? AND notifier_id = ? AND code_error_at < ?"
        values = (self._owner_id, notifier_id, turned_on_at)
        if self._conn.execute(
            f"SELECT 1 FROM trade_queue_notifiers WHERE {is_from_before}", values,
        ).fetchone() is None:
            return
        with write_transaction(self._conn):
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET code_error = NULL, code_error_at = NULL"
                f" WHERE {is_from_before}",
                values,
            )

    def _forget_code_error_once_solved(self, notifier_id: str) -> None:
        """Delete the last error of the code after a write, unless a trade that failed waits.

        Code can fail for one trade and work for the next: the owner then
        still needs the error of the one that waits.
        """
        self._conn.execute(
            "UPDATE trade_queue_notifiers SET code_error = NULL, code_error_at = NULL"
            " WHERE owner_id = ? AND notifier_id = ? AND code_error IS NOT NULL"
            "  AND NOT EXISTS (SELECT 1 FROM deliveries"
            "   WHERE deliveries.owner_id = trade_queue_notifiers.owner_id"
            "    AND deliveries.notifier_id = trade_queue_notifiers.notifier_id"
            "    AND deliveries.state = 'waiting' AND deliveries.failure_count > 0)",
            (self._owner_id, notifier_id),
        )

    def get_error_detail(self, key: DeliveryKey) -> str | None:
        """Return the owner's detail of the delivery's last failure, decrypted.

        Raises:
            DamagedValueError: When what is stored can never be read.
        """
        row = self._conn.execute(
            f"SELECT error_detail FROM deliveries WHERE owner_id = ? AND {_KEY_COLUMNS}",
            (self._owner_id, *_key_values(key)),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        return decrypt_value(
            row[0], error_detail_place(self._owner_id, key), EncryptionKeys(self._key),
        )

    def find_last_problem(self, notifier_id: str) -> LastProblem | None:
        """Return what last went wrong for the notifier. None when nothing did since.

        In this order: the server problem that holds back every trade, the last
        failure of a trade that still waits, and the last delivery that ended,
        when it failed.

        Raises:
            StoredValueError: When what is stored cannot be read.
        """
        server_problem = find_server_problem_in(self.get_notifier_state(notifier_id))
        if server_problem is not None:
            return server_problem
        return self.find_last_delivery_problem(notifier_id)

    def find_last_delivery_problem(self, notifier_id: str) -> LastProblem | None:
        """Return what last went wrong with a delivery of the notifier. None when nothing did since.

        ``find_last_problem`` without a server problem, which is only known
        while it holds the notifier back: ``try_at_once`` ends it before
        anything is tried.

        An open console keeps asking for it, so neither statement walks the
        rows of a notifier that has no problem or is paused. The first names
        its index: in one by time, the delivered rows come before the one it
        looks for.

        Raises:
            StoredValueError: When what is stored cannot be read.
        """
        waiting = self._conn.execute(
            "SELECT relay_id, delivery_id, replay_id, last_error, updated_at"
            " FROM deliveries INDEXED BY deliveries_waiting"
            " WHERE owner_id = ? AND notifier_id = ? AND state = 'waiting' AND failure_count > 0"
            " ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (self._owner_id, notifier_id),
        ).fetchone()
        if waiting is not None:
            relay_id, delivery_id, replay_id, last_error, failed_at = waiting
            detail = self.get_error_detail(DeliveryKey(
                relay_id=RelayId(relay_id), delivery_id=delivery_id,
                notifier_id=notifier_id, replay_id=replay_id,
            ))
            return LastProblem(
                is_server_problem=False, message=detail or last_error or "", at=failed_at,
            )
        ended = self._conn.execute(
            "SELECT state, last_error, updated_at FROM deliveries"
            f" WHERE owner_id = ? AND notifier_id = ? AND {WAS_TRIED_CONDITION}"
            "  AND state IN ('delivered', 'failed')"
            " ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (self._owner_id, notifier_id),
        ).fetchone()
        if ended is None or ended[0] != "failed":
            return None
        return LastProblem(is_server_problem=False, message=ended[1] or "", at=ended[2])

    def postpone_deliveries(
        self,
        notifier_id: str,
        *,
        relay_id: RelayId | None,
        until: int,
        try_round: int,
        now: int,
    ) -> None:
        """Have the notifier's due deliveries tried again at *until*, without a failure.

        Those of one relay, or of all with None. For trades that cannot be
        written now for a reason that is nobody's fault: the notifier is
        paused or no longer sends for that relay. Not applied when the owner
        saved the notifier meanwhile (see ``record_failure``).
        """
        with write_transaction(self._conn):
            self._conn.execute(
                "UPDATE deliveries SET next_attempt_at = ?"
                " WHERE owner_id = ? AND notifier_id = ? AND state = 'waiting'"
                "  AND next_attempt_at <= ? AND (? IS NULL OR relay_id = ?)"
                "  AND ? = (SELECT COALESCE(MAX(try_round), 0) FROM trade_queue_notifiers"
                "   WHERE owner_id = deliveries.owner_id"
                "    AND notifier_id = deliveries.notifier_id)",
                (until, self._owner_id, notifier_id, now, relay_id, relay_id, try_round),
            )

    def postpone_delivery(self, key: DeliveryKey, *, until: int, try_round: int) -> None:
        """Have one waiting delivery tried again at *until*, without a failure."""
        with write_transaction(self._conn):
            self._conn.execute(
                "UPDATE deliveries SET next_attempt_at = ?"
                f" WHERE owner_id = ? AND {_KEY_COLUMNS} AND state = 'waiting'"
                "  AND ? = (SELECT COALESCE(MAX(try_round), 0) FROM trade_queue_notifiers"
                "   WHERE owner_id = deliveries.owner_id"
                "    AND notifier_id = deliveries.notifier_id)",
                (until, self._owner_id, *_key_values(key), try_round),
            )

    def end_delivery(
        self, key: DeliveryKey, *, error: str, reports_loss: bool, now: int,
    ) -> bool:
        """End a waiting delivery whose remaining trades will never be written.

        Its parts are deleted and their trades counted as lost. With
        *reports_loss* the owner is told in the next email about trades that
        were not delivered. Returns False when it no longer waited.
        """
        with write_transaction(self._conn):
            return self._end_waiting(
                _KEY_COLUMNS, _key_values(key),
                error=error, reports_loss=reports_loss, now=now,
            ) > 0

    def end_deliveries_of_notifier(
        self, notifier_id: str, *, error: str, reports_loss: bool, now: int,
    ) -> int:
        """End every waiting delivery of one notifier. Returns how many."""
        with write_transaction(self._conn):
            return self._end_waiting(
                "notifier_id = ?", (notifier_id,),
                error=error, reports_loss=reports_loss, now=now,
            )

    def _end_waiting(
        self,
        condition: str,
        values: tuple[str, ...],
        *,
        error: str,
        reports_loss: bool,
        now: int,
    ) -> int:
        """End the waiting deliveries that match *condition*. Inside a transaction."""
        self._conn.execute(
            "DELETE FROM trade_queue_parts WHERE owner_id = ?"
            " AND (relay_id, delivery_id, notifier_id, replay_id) IN ("
            "  SELECT relay_id, delivery_id, notifier_id, replay_id FROM deliveries"
            f"  WHERE owner_id = ? AND state = 'waiting' AND {condition})",
            (self._owner_id, self._owner_id, *values),
        )
        return self._conn.execute(
            "UPDATE deliveries SET state = 'failed', is_resent_by_engine = 0,"
            "  lost_trade_count = trade_count - written_trade_count, stored_bytes = 0,"
            "  last_error = ?, error_detail = NULL, next_attempt_at = NULL,"
            "  is_loss_reported = ?, updated_at = ?"
            f" WHERE owner_id = ? AND state = 'waiting' AND {condition}",
            (error, int(not reports_loss), now, self._owner_id, *values),
        ).rowcount

    # ── What the queue knows about a notifier ────────────────────────

    def get_notifier_state(self, notifier_id: str) -> NotifierQueueState:
        """Return the queue's state of a notifier: a new one when it has none."""
        row = self._conn.execute(
            f"SELECT {_NOTIFIER_STATE_COLUMNS}"
            " FROM trade_queue_notifiers WHERE owner_id = ? AND notifier_id = ?",
            (self._owner_id, notifier_id),
        ).fetchone()
        return _NEW_NOTIFIER_STATE if row is None else _to_notifier_state(row)

    def get_notifier_state_and_code_error(
        self, notifier_id: str,
    ) -> tuple[NotifierQueueState, SavedCodeError | None]:
        """Return ``get_notifier_state`` and ``find_code_error`` from one read of the row.

        For what is asked for both again and again, such as the console's list.

        Raises:
            StoredValueError: When the stored error cannot be read.
        """
        row = self._conn.execute(
            f"SELECT {_NOTIFIER_STATE_COLUMNS}, code_error, code_error_at"
            " FROM trade_queue_notifiers WHERE owner_id = ? AND notifier_id = ?",
            (self._owner_id, notifier_id),
        ).fetchone()
        if row is None:
            return _NEW_NOTIFIER_STATE, None
        *state_values, stored_code_error, code_error_at = row
        return _to_notifier_state(state_values), (
            None if stored_code_error is None
            else self._to_saved_code_error(notifier_id, stored_code_error, code_error_at)
        )

    def _create_notifier_state_if_missing(self, notifier_id: str) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO trade_queue_notifiers"
            " (owner_id, notifier_id, try_round, hold_failure_count) VALUES (?, ?, 0, 0)",
            (self._owner_id, notifier_id),
        )

    def record_notifier_failure(
        self, notifier_id: str, *, hold_cause: HoldCause | None, try_round: int, now: int,
        is_reported: bool = False, min_hold_s: int = 0, counts_towards_pause: bool = False,
    ) -> RecordedFailure | None:
        """Record that a write for the notifier failed, and hold it back if asked.

        With a *hold_cause*, none of its trades is tried until a delay has
        passed: a minute for ``server``, else the queue's schedule over
        its failures in a row, and *min_hold_s* when that is longer.
        ``server`` is not the notifier's failure: only the time of its
        last failure is recorded, not a failure in a row nor a first one.

        *is_reported*: its owner was emailed about this one by the notifier.
        It is not the first failure then, so that a later one of another kind
        still is. *counts_towards_pause*: see ``record_counted_failure``.

        Returns None, and writes nothing, when the owner saved the notifier
        since the attempt began.
        """
        with write_transaction(self._conn):
            self._create_notifier_state_if_missing(notifier_id)
            state = self.get_notifier_state(notifier_id)
            if state.try_round != try_round:
                return None
            if hold_cause == "server":
                server_failure_held_until = now + max(SERVER_FAILURE_RETRY_DELAY_S, min_hold_s)
                self._conn.execute(
                    "UPDATE trade_queue_notifiers SET held_until = ?, hold_cause = ?,"
                    "  last_failure_at = ?"
                    " WHERE owner_id = ? AND notifier_id = ?",
                    (server_failure_held_until, hold_cause, now, self._owner_id, notifier_id),
                )
                return RecordedFailure(is_first_failure=False, held_until=server_failure_held_until)
            hold_failure_count = state.hold_failure_count + (hold_cause is not None)
            held_until = None if hold_cause is None else (
                now + max(retry_delay_s(hold_failure_count), min_hold_s)
            )
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET"
                "  held_until = ?, hold_cause = ?, hold_failure_count = ?,"
                "  first_failure_at = COALESCE(first_failure_at, ?), last_failure_at = ?"
                " WHERE owner_id = ? AND notifier_id = ?",
                (
                    held_until, hold_cause, hold_failure_count, None if is_reported else now,
                    now, self._owner_id, notifier_id,
                ),
            )
            if counts_towards_pause:
                self._count_failure(notifier_id, now)
        return RecordedFailure(
            is_first_failure=state.first_failure_at is None and not is_reported,
            held_until=held_until,
        )

    def _count_failure(self, notifier_id: str, now: int) -> None:
        self._conn.execute(
            "UPDATE trade_queue_notifiers SET failing_since = COALESCE(failing_since, ?),"
            "  last_counted_failure_at = ? WHERE owner_id = ? AND notifier_id = ?",
            (now, now, self._owner_id, notifier_id),
        )

    def record_counted_failure(self, notifier_id: str, *, try_round: int, now: int) -> None:
        """Record a failure that counts towards a pause, and nothing else.

        For a write that no other method records a failure of: a direct send,
        or the last send of a part that is given up. Not applied when the
        owner saved the notifier meanwhile (see ``record_notifier_failure``).
        """
        with write_transaction(self._conn):
            self._create_notifier_state_if_missing(notifier_id)
            if self.get_notifier_state(notifier_id).try_round == try_round:
                self._count_failure(notifier_id, now)

    def hold_for_wait(
        self, notifier_id: str, *, cause: WaitCause, until: int, try_round: int, now: int,
    ) -> None:
        """Try none of the notifier's trades before *until*, without a failure.

        Its failures in a row stay as they are. Not applied when the owner
        saved the notifier meanwhile (see ``record_notifier_failure``).
        """
        with write_transaction(self._conn):
            self._create_notifier_state_if_missing(notifier_id)
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET held_until = ?, hold_cause = ?"
                " WHERE owner_id = ? AND notifier_id = ? AND try_round = ?",
                (max(until, now + 1), cause, self._owner_id, notifier_id, try_round),
            )

    def find_limit_wait(self, notifier_id: str, *, now: int) -> LimitWait | None:
        """Return the limit that the notifier waits for now. None when it waits for none."""
        return find_limit_wait_in(self.get_notifier_state(notifier_id), now=now)

    # ── The limit on rows ────────────────────────────────────────────

    def count_rows(self, row_count: int, *, now: int) -> int | None:
        """Count rows that are about to be written, if the limit per hour allows them.

        Returns None when they were counted. Otherwise nothing changed, and
        the result is when there is room for them. One transaction checks and
        counts, so two threads of one owner cannot pass the limit together.
        """
        minute = now // 60
        # A minute counts until all of it is an hour old.
        oldest_minute = minute - 60
        with write_transaction(self._conn):
            counts: list[tuple[int, int]] = self._conn.execute(
                "SELECT counted_minute, row_count FROM trade_queue_row_counts"
                " WHERE owner_id = ? AND counted_minute >= ? ORDER BY counted_minute",
                (self._owner_id, oldest_minute),
            ).fetchall()
            too_many = sum(count for _, count in counts) + row_count - MAX_ROWS_PER_HOUR
            if too_many <= 0:
                self._conn.execute(
                    "INSERT INTO trade_queue_row_counts (owner_id, counted_minute, row_count)"
                    " VALUES (?, ?, ?) ON CONFLICT (owner_id, counted_minute)"
                    " DO UPDATE SET row_count = row_count + excluded.row_count",
                    (self._owner_id, minute, row_count),
                )
                return None
        for counted_minute, count in counts:
            too_many -= count
            if too_many <= 0:
                return (counted_minute + 61) * 60
        raise RuntimeError(f"{row_count} rows can never be written: the limit is lower")

    def give_back_rows(self, row_count: int, *, counted_at: int) -> None:
        """Undo ``count_rows`` for rows that were not written. *counted_at* is its *now*."""
        with write_transaction(self._conn):
            self._conn.execute(
                "UPDATE trade_queue_row_counts SET row_count = MAX(row_count - ?, 0)"
                " WHERE owner_id = ? AND counted_minute = ?",
                (row_count, self._owner_id, counted_at // 60),
            )

    def record_notifier_success(self, notifier_id: str, *, now: int) -> None:
        """Record that a part was written: the notifier is no longer held back.

        That it is not failing any more is recorded with the part
        (``record_part_written``).
        """
        with write_transaction(self._conn):
            self._create_notifier_state_if_missing(notifier_id)
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET held_until = NULL, hold_cause = NULL,"
                "  hold_failure_count = 0, first_failure_at = NULL, last_success_at = ?"
                " WHERE owner_id = ? AND notifier_id = ?",
                (now, self._owner_id, notifier_id),
            )

    def record_direct_success(self, notifier_id: str, *, now: int) -> None:
        """Record that a direct send wrote a part: the notifier is not failing any more.

        What holds back its waiting trades stays: after a write without an
        answer, the next try must not come sooner.
        """
        with write_transaction(self._conn):
            self._create_notifier_state_if_missing(notifier_id)
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET last_success_at = ?"
                " WHERE owner_id = ? AND notifier_id = ?",
                (now, self._owner_id, notifier_id),
            )
            self._forget_failing(notifier_id)
            self._forget_code_error_once_solved(notifier_id)

    def _forget_failing(self, notifier_id: str) -> None:
        self._conn.execute(
            "UPDATE trade_queue_notifiers SET failing_since = NULL,"
            "  last_counted_failure_at = NULL, pause_warning_due_since = NULL"
            " WHERE owner_id = ? AND notifier_id = ?",
            (self._owner_id, notifier_id),
        )

    @overload
    def try_at_once(
        self, notifier_id: str, *, now: int, is_turned_on: bool = False,
    ) -> int: ...

    @overload
    def try_at_once(
        self, notifier_id: str, *, now: int, unless_send_unanswered: bool,
    ) -> int | None: ...

    def try_at_once(
        self,
        notifier_id: str,
        *,
        now: int,
        unless_send_unanswered: bool = False,
        is_turned_on: bool = False,
    ) -> int | None:
        """Make every waiting trade of the notifier due now. Returns how many deliveries.

        For a save of the notifier, or a reconnection of what it writes
        through: the owner may just have fixed it. A failure of an attempt
        that began before this does not delay the try (``try_round``). The
        notifier stays failing, but is not paused before a later try fails.
        With *is_turned_on*, its owner has just turned it on: it starts anew,
        as if it had never failed, and the last error of its code is deleted.

        With *unless_send_unanswered*, nothing changes and None is returned
        while a part of the notifier was sent without an answer: each further
        send without one brings it closer to being given up, so its next try
        keeps its time. This is for a request, which repairs nothing: the last
        failure still counts towards a pause, and no new ``try_round`` begins.
        An attempt that is under way is then the try that was asked for, and
        its failure is recorded like any other: a request that is repeated
        while the attempts last would otherwise keep every one of them from
        being recorded, and the notifier from being held back or paused.
        """
        with write_transaction(self._conn):
            if unless_send_unanswered and self._conn.execute(
                "SELECT 1 FROM trade_queue_parts"
                " WHERE owner_id = ? AND notifier_id = ? AND unanswered_send_count > 0 LIMIT 1",
                (self._owner_id, notifier_id),
            ).fetchone() is not None:
                return None
            self._create_notifier_state_if_missing(notifier_id)
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET"
                "  held_until = NULL, hold_cause = NULL, hold_failure_count = 0"
                " WHERE owner_id = ? AND notifier_id = ?",
                (self._owner_id, notifier_id),
            )
            if not unless_send_unanswered:
                self._conn.execute(
                    "UPDATE trade_queue_notifiers SET try_round = try_round + 1,"
                    "  last_counted_failure_at = NULL"
                    " WHERE owner_id = ? AND notifier_id = ?",
                    (self._owner_id, notifier_id),
                )
            if is_turned_on:
                self._forget_failing(notifier_id)
                self._forget_code_error(notifier_id)
                self._conn.execute(
                    "UPDATE trade_queue_notifiers SET first_failure_at = NULL"
                    " WHERE owner_id = ? AND notifier_id = ?",
                    (self._owner_id, notifier_id),
                )
            return self._conn.execute(
                "UPDATE deliveries SET next_attempt_at = ?"
                " WHERE owner_id = ? AND notifier_id = ? AND state = 'waiting'",
                (now, self._owner_id, notifier_id),
            ).rowcount

    def apply_keep_unsent_days(self, notifier_id: str, days: int) -> int:
        """Keep the notifier's waiting trades for *days* from when each was queued.

        Fewer days and more days both apply to what already waits. Returns
        how many deliveries changed. Writes only when one has another time:
        the upkeep asks every minute.
        """
        is_kept_otherwise = (
            "owner_id = ? AND notifier_id = ? AND state = 'waiting' AND keep_until != queued_at + ?"
        )
        values = (self._owner_id, notifier_id, days * 86400)
        if self._conn.execute(
            f"SELECT 1 FROM deliveries WHERE {is_kept_otherwise} LIMIT 1", values,
        ).fetchone() is None:
            return 0
        with write_transaction(self._conn):
            return self._conn.execute(
                f"UPDATE deliveries SET keep_until = queued_at + ? WHERE {is_kept_otherwise}",
                (days * 86400, *values),
            ).rowcount

    def forget_notifier(self, notifier_id: str) -> None:
        """Delete what the queue knows about a notifier that was deleted.

        Not its delivery rows, which stay as the record of what happened.
        """
        with write_transaction(self._conn):
            for table in (
                "trade_queue_notifiers", "trade_queue_emails", "trade_queue_seen_trades",
                "trade_queue_direct_sends",
            ):
                self._conn.execute(
                    f"DELETE FROM {table} WHERE owner_id = ? AND notifier_id = ?",
                    (self._owner_id, notifier_id),
                )

    # ── A notifier that keeps failing (``failing_notifiers``) ────────

    def mark_sending_directly(self, notifier_id: str, *, now: int) -> int:
        """Commit that a direct send for the notifier begins. Returns its ``try_round``."""
        with write_transaction(self._conn):
            self._create_notifier_state_if_missing(notifier_id)
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET sending_directly_since = ?"
                " WHERE owner_id = ? AND notifier_id = ?",
                (now, self._owner_id, notifier_id),
            )
            return self.get_notifier_state(notifier_id).try_round

    def clear_sending_directly(self, notifier_id: str) -> None:
        """Record that the direct send ended, whatever became of it."""
        with write_transaction(self._conn):
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET sending_directly_since = NULL"
                " WHERE owner_id = ? AND notifier_id = ?",
                (self._owner_id, notifier_id),
            )

    def is_send_under_way(self, notifier_id: str, *, begun_after: int) -> bool:
        """Whether a write for the notifier that began after *begun_after* has not ended.

        One that began earlier was cut off by a crash.
        """
        return self._conn.execute(
            "SELECT 1 FROM trade_queue_parts"
            " WHERE owner_id = ? AND notifier_id = ? AND sending_since > ?"
            " UNION ALL SELECT 1 FROM trade_queue_notifiers"
            " WHERE owner_id = ? AND notifier_id = ? AND sending_directly_since > ? LIMIT 1",
            (
                self._owner_id, notifier_id, begun_after,
                self._owner_id, notifier_id, begun_after,
            ),
        ).fetchone() is not None

    def set_pause_warning_due_since(self, notifier_id: str, due_since: int | None) -> None:
        """Store since when the owner has to be warned of a pause. None: not any more."""
        with write_transaction(self._conn):
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET pause_warning_due_since = ?"
                " WHERE owner_id = ? AND notifier_id = ? AND failing_since IS NOT NULL",
                (due_since, self._owner_id, notifier_id),
            )

    def forget_failures_before(self, notifier_id: str, turned_on_at: int) -> None:
        """Have the notifier fail since no earlier than it was turned on.

        An error of its code from before is deleted as well.

        For when ``try_at_once`` could not record that it was.
        """
        with write_transaction(self._conn):
            self._conn.execute(
                "UPDATE trade_queue_notifiers SET pause_warning_due_since = NULL,"
                "  failing_since = CASE WHEN last_counted_failure_at >= ?"
                "   THEN last_counted_failure_at END,"
                "  last_counted_failure_at = CASE WHEN last_counted_failure_at >= ?"
                "   THEN last_counted_failure_at END,"
                "  code_error = CASE WHEN code_error_at >= ? THEN code_error END,"
                "  code_error_at = CASE WHEN code_error_at >= ? THEN code_error_at END"
                " WHERE owner_id = ? AND notifier_id = ? AND failing_since < ?",
                (
                    turned_on_at, turned_on_at, turned_on_at, turned_on_at,
                    self._owner_id, notifier_id, turned_on_at,
                ),
            )

    def refuse_begun_attempts_without_commit(self, notifier_id: str) -> None:
        """Have ``begin_send`` refuse every attempt that began before this.

        Inside a transaction the caller commits: the notifier is being paused.
        """
        self._conn.execute(
            "UPDATE trade_queue_notifiers SET try_round = try_round + 1"
            " WHERE owner_id = ? AND notifier_id = ?",
            (self._owner_id, notifier_id),
        )

    def move_failing_times_back(self, notifier_id: str, *, seconds: int) -> bool:
        """Make the notifier fail for longer than it does. False when it is not failing.

        For the local stack only (``routes/fake_failing_days.py``).
        """
        with write_transaction(self._conn):
            return self._conn.execute(
                "UPDATE trade_queue_notifiers SET failing_since = failing_since - ?,"
                "  pause_warning_due_since = pause_warning_due_since - ?"
                " WHERE owner_id = ? AND notifier_id = ? AND failing_since IS NOT NULL",
                (seconds, seconds, self._owner_id, notifier_id),
            ).rowcount > 0

    # ── Emails ───────────────────────────────────────────────────────

    def is_email_due(self, notifier_id: str, kind: EmailKind, *, interval_s: int, now: int) -> bool:
        """True when no email of this kind was sent about the notifier for *interval_s*."""
        row = self._conn.execute(
            "SELECT sent_at FROM trade_queue_emails"
            " WHERE owner_id = ? AND notifier_id = ? AND kind = ?",
            (self._owner_id, notifier_id, kind),
        ).fetchone()
        return row is None or now - row[0] >= interval_s

    def was_emailed_since(self, notifier_id: str, kind: EmailKind, since: int) -> bool:
        """Whether an email of this kind was sent about the notifier at *since* or later."""
        return self._conn.execute(
            "SELECT 1 FROM trade_queue_emails"
            " WHERE owner_id = ? AND notifier_id = ? AND kind = ? AND sent_at >= ?",
            (self._owner_id, notifier_id, kind, since),
        ).fetchone() is not None

    def record_email(self, notifier_id: str, kind: EmailKind, *, now: int) -> None:
        """Record that an email of this kind was sent about the notifier."""
        with write_transaction(self._conn):
            self._conn.execute(
                "INSERT INTO trade_queue_emails (owner_id, notifier_id, kind, sent_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT (owner_id, notifier_id, kind) DO UPDATE SET sent_at = excluded.sent_at",
                (self._owner_id, notifier_id, kind, now),
            )

    def summarise_unreported_losses(self, notifier_id: str) -> LossSummary:
        """Sum up the notifier's deliveries that lost trades and were not reported yet."""
        rows = self._conn.execute(
            "SELECT rowid, lost_trade_count FROM deliveries"
            " WHERE owner_id = ? AND notifier_id = ? AND state = 'failed'"
            "  AND queued_at IS NOT NULL AND is_resent_by_engine = 0 AND is_loss_reported = 0",
            (self._owner_id, notifier_id),
        ).fetchall()
        return LossSummary(
            delivery_count=len(rows),
            lost_trade_count=sum(lost for _, lost in rows),
            row_ids=tuple(row_id for row_id, _ in rows),
        )

    def record_losses_reported(self, summary: LossSummary) -> None:
        """Mark the deliveries of *summary* as reported to their owner."""
        with write_transaction(self._conn):
            self._conn.executemany(
                "UPDATE deliveries SET is_loss_reported = 1 WHERE owner_id = ? AND rowid = ?",
                [(self._owner_id, row_id) for row_id in summary.row_ids],
            )
