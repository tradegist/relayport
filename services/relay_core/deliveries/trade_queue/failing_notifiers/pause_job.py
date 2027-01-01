"""The job that warns about notifiers that keep failing, and pauses them.

It runs on the event loop, because a pause takes the lock that guards every
change of a notifier, and reloads the running relays, as a change made in the
web console does. Everything that blocks runs in a worker thread.

Each pass, every minute:

    1. Since when each owner has to be warned is stored.
    2. The warnings that were not sent are.
    3. Each notifier whose time is up is paused, one at a time.
    4. The pauses that nobody was told about are emailed.

The emails follow from what is stored, not from what this process just did: a
stop or a crash between a pause and its email delays the email. One between
the email and the record of it has it sent twice.

A pause is one commit to the console db, made while the write lock of the
deliveries db is held. So whatever else happens to the notifier is either
before it, and then seen by the check, or after it:

    a written trade      — recorded before: it is not failing any more.
    a write that goes on — the pause waits for the next pass.
    a write in the making — ``begin_send`` refuses it afterwards.
    a save, a deletion   — they hold the same lock for changes.
    a reconnection       — before: the last failure is forgotten. After: the
                           notifier stays paused until its owner turns it on.
"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from relay_core.console_db.all_owners import list_notifiers_paused_by_relayport_of_all_owners
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.notifiers import OwnedNotifiers, RelayPortPause
from relay_core.notifier.queued_notifier import QueuedNotifier
from relay_core.notifier.records import (
    NotifierRecord,
    build_notifier,
    load_records,
    record_from_row,
)
from relay_core.notifier.relay_scope import apply_notifiers
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

from ...store import connect as connect_deliveries_db
from ..alerts import alert_owner
from ..all_owners import list_failing_notifiers_of_all_owners
from ..limits import PAUSE_EMAIL_INTERVAL_S, PAUSE_LOOK_INTERVAL_S, SENDING_GRACE_S
from ..store import OwnedTradeQueue, write_transaction
from .emails import (
    NotifierToWarnAbout,
    PausedNotifierToTell,
    pause_warning_email,
    paused_email,
)
from .rules import FailingNotifier, find_failing_notifier, is_older_than_turning_on, to_epoch

if TYPE_CHECKING:
    from relay_core import BrokerRelay

log = logging.getLogger("deliveries.trade_queue.failing_notifiers")

# The relays of an owner without an enabled notifier, each with the ids of its
# paused ones.
_RelaysWithoutNotifier = Mapping[OwnerId, Mapping[RelayId, frozenset[str]]]


@dataclass(frozen=True, slots=True)
class _Candidate:
    """An enabled notifier that fails, as both databases hold it now."""

    record: NotifierRecord
    failing: FailingNotifier


def _to_iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _find_candidate(
    record: NotifierRecord | None, queue: OwnedTradeQueue, notifier_id: str,
) -> _Candidate | None:
    """Return the notifier if it is on and failing."""
    if record is None or not record.enabled:
        return None
    notifier = build_notifier(record)
    if not isinstance(notifier, QueuedNotifier):
        return None
    failing = find_failing_notifier(
        queue.get_notifier_state(notifier_id),
        turned_on_at=record.turned_on_at, keep_unsent_days=notifier.keep_unsent_days,
    )
    return None if failing is None else _Candidate(record, failing)


class FailingNotifierPauseJob:
    """The pass, and the loop that repeats it (see the module docstring)."""

    def __init__(
        self,
        relays: Mapping[RelayId, "BrokerRelay"],
        mutation_lock: asyncio.Lock,
        *,
        clock: Callable[[], float] = time.time,
        look_interval_s: float = PAUSE_LOOK_INTERVAL_S,
    ) -> None:
        """*mutation_lock* is the one the web console holds for every change of a notifier."""
        self._relays = relays
        self._mutation_lock = mutation_lock
        self._clock = clock
        self._look_interval_s = look_interval_s

    async def run_forever(self) -> None:
        while True:
            await self.run_once()
            await asyncio.sleep(self._look_interval_s)

    async def run_once(self) -> None:
        """Do one pass. Never raises: a step that fails is logged, and the next pass repeats it."""
        try:
            await asyncio.to_thread(self._update_warnings)
            await asyncio.to_thread(self._send_warnings)
            for owner_id, notifier_id in await asyncio.to_thread(self._list_to_pause):
                await self._pause(owner_id, notifier_id)
        except Exception as exc:
            # The type only: a message can hold a path or a stored value.
            log.error("The check for failing notifiers failed (%s)", type(exc).__name__)
        try:
            await asyncio.to_thread(self._send_pause_emails, self._find_relays_without_notifier())
        except Exception as exc:
            log.error("The emails about paused notifiers failed (%s)", type(exc).__name__)

    def _find_relays_without_notifier(self) -> _RelaysWithoutNotifier:
        """On the event loop: the lists of a relay are replaced there."""
        found: dict[OwnerId, dict[RelayId, frozenset[str]]] = {}
        for relay in self._relays.values():
            if relay.owner_id is not None and not relay.notifiers:
                found.setdefault(relay.owner_id, {})[relay.id] = frozenset(
                    paused.id for paused in relay.paused_notifiers
                )
        return found

    # ── What is failing ──────────────────────────────────────────────

    def _iterate_candidates(
        self, console_conn: sqlite3.Connection, deliveries_conn: sqlite3.Connection,
    ) -> Iterator[tuple[OwnerId, OwnedTradeQueue, _Candidate]]:
        """Go through the enabled failing notifiers of every owner.

        One that cannot be read is logged, and hides no other.
        """
        for owner_id, notifier_id in list_failing_notifiers_of_all_owners(deliveries_conn):
            queue = OwnedTradeQueue(deliveries_conn, owner_id)
            try:
                row = OwnedNotifiers(console_conn, owner_id).get_notifier(notifier_id)
                record = None if row is None else record_from_row(row)
                candidate = _find_candidate(record, queue, notifier_id)
            except Exception as exc:
                log.error(
                    "Failing notifier %s could not be checked (%s)",
                    notifier_id, type(exc).__name__,
                )
                continue
            if candidate is not None:
                yield owner_id, queue, candidate

    def _correct_stored_failures(
        self, console_conn: sqlite3.Connection, deliveries_conn: sqlite3.Connection,
    ) -> None:
        """Do what a deletion, or turning a notifier on, could not write to the deliveries db."""
        for owner_id, notifier_id in list_failing_notifiers_of_all_owners(deliveries_conn):
            queue = OwnedTradeQueue(deliveries_conn, owner_id)
            try:
                row = OwnedNotifiers(console_conn, owner_id).get_notifier(notifier_id)
            except Exception as exc:
                log.error(
                    "Failing notifier %s could not be read (%s)", notifier_id, type(exc).__name__,
                )
                continue
            if row is None:
                if queue.count_waiting_trades(notifier_id) == 0:
                    # Else the upkeep of the queue ends its trades and forgets it.
                    queue.forget_notifier(notifier_id)
            elif row.turned_on_at is not None and is_older_than_turning_on(
                queue.get_notifier_state(notifier_id), row.turned_on_at,
            ):
                queue.forget_failures_before(notifier_id, to_epoch(row.turned_on_at))

    # ── The warning ──────────────────────────────────────────────────

    def _update_warnings(self) -> None:
        """Store since when each owner has to be warned. Blocking (SQLite)."""
        now = int(self._clock())
        with connect_console_db() as console_conn, connect_deliveries_db() as deliveries_conn:
            self._correct_stored_failures(console_conn, deliveries_conn)
            for _, queue, candidate in self._iterate_candidates(console_conn, deliveries_conn):
                notifier_id, failing = candidate.record.id, candidate.failing
                if failing.is_warning_outdated(now):
                    queue.set_pause_warning_due_since(notifier_id, None)
                elif failing.needs_warning(now):
                    queue.set_pause_warning_due_since(notifier_id, now)

    def _send_warnings(self) -> None:
        """Email each owner once about all of their notifiers that need it. Blocking."""
        now = int(self._clock())
        with connect_console_db() as console_conn, connect_deliveries_db() as deliveries_conn:
            by_owner: dict[OwnerId, tuple[OwnedTradeQueue, list[_Candidate]]] = {}
            for owner_id, queue, candidate in self._iterate_candidates(
                console_conn, deliveries_conn,
            ):
                by_owner.setdefault(owner_id, (queue, []))[1].append(candidate)
            for owner_id, (queue, candidates) in by_owner.items():
                self._warn_owner(owner_id, queue, candidates, now)

    def _warn_owner(
        self, owner_id: OwnerId, queue: OwnedTradeQueue, candidates: Sequence[_Candidate], now: int,
    ) -> None:
        unsent = [
            candidate for candidate in candidates
            if candidate.failing.warning_due_since is not None
            and not queue.was_emailed_since(
                candidate.record.id, "pause_warning", candidate.failing.warning_due_since,
            )
        ]
        if not unsent:
            return
        joining = [
            candidate for candidate in candidates if candidate.failing.can_join_warning(now)
        ]
        for candidate in joining:
            queue.set_pause_warning_due_since(candidate.record.id, now)
        to_warn_about = [
            NotifierToWarnAbout(
                notifier_id=candidate.record.id, name=candidate.record.name,
                failing_since=candidate.failing.failing_since, pauses_at=pauses_at,
            )
            for candidate in [*unsent, *(self._with_warning(joined, now) for joined in joining)]
            if (pauses_at := candidate.failing.pauses_at) is not None
        ]
        subject, body = pause_warning_email(to_warn_about)
        result = alert_owner(
            owner_id, subject=subject, body=body,
            # Of its own for each warning: the cooldown of ``send_alert`` must not
            # hold back one that is about other notifiers, or a later one.
            key=f"trade-queue:pause_warning:{owner_id}:{unsent[0].record.id}"
                f":{unsent[0].failing.warning_due_since}",
        )
        if result in ("sent", "not_configured"):
            for notifier in to_warn_about:
                queue.record_email(notifier.notifier_id, "pause_warning", now=now)

    @staticmethod
    def _with_warning(candidate: _Candidate, now: int) -> _Candidate:
        return _Candidate(candidate.record, replace(candidate.failing, warning_due_since=now))

    # ── The pause ────────────────────────────────────────────────────

    def _list_to_pause(self) -> list[tuple[OwnerId, str]]:
        now = int(self._clock())
        with connect_console_db() as console_conn, connect_deliveries_db() as deliveries_conn:
            return [
                (owner_id, candidate.record.id)
                for owner_id, _, candidate in self._iterate_candidates(
                    console_conn, deliveries_conn,
                )
                if candidate.failing.must_be_paused(now)
            ]

    async def _pause(self, owner_id: OwnerId, notifier_id: str) -> None:
        """Pause one notifier if it still must be, and reload its owner's relays."""
        try:
            async with self._mutation_lock:
                records = await asyncio.to_thread(self._pause_sync, owner_id, notifier_id)
                if records is None:
                    return
                apply_notifiers(self._relays.values(), owner_id=owner_id, records=records)
        except Exception as exc:
            log.error(
                "Failing notifier %s could not be paused (%s) — tried again in a minute",
                notifier_id, type(exc).__name__,
            )
            return
        log.warning("Notifier %s was paused: it wrote no trade for days", notifier_id)

    def _pause_sync(self, owner_id: OwnerId, notifier_id: str) -> list[NotifierRecord] | None:
        """Check again and commit the pause. Returns the owner's notifiers, None without a pause."""
        now = int(self._clock())
        records: list[NotifierRecord] | None = None
        try:
            with connect_console_db() as console_conn, connect_deliveries_db() as deliveries_conn:
                queue = OwnedTradeQueue(deliveries_conn, owner_id)
                # Always the console db first. Nothing takes the two the other way round.
                console_conn.execute("BEGIN IMMEDIATE")
                with write_transaction(deliveries_conn):
                    notifiers = OwnedNotifiers(console_conn, owner_id)
                    row = notifiers.get_notifier(notifier_id)
                    candidate = _find_candidate(
                        None if row is None else record_from_row(row), queue, notifier_id,
                    )
                    if (
                        candidate is None
                        or not candidate.failing.must_be_paused(now)
                        or queue.is_send_under_way(
                            notifier_id, begun_after=now - SENDING_GRACE_S,
                        )
                    ):
                        return None
                    notifiers.pause_without_commit(notifier_id, RelayPortPause(
                        paused_at=_to_iso(now), after_days=candidate.failing.pause_after_days,
                    ))
                    paused_records = load_records(notifiers.list_notifiers())
                    queue.refuse_begun_attempts_without_commit(notifier_id)
                    console_conn.commit()
                    records = paused_records
        except sqlite3.Error as exc:
            if records is None:
                raise
            # It is paused. A write that was being made goes through once more.
            log.warning(
                "Notifier %s was paused, but the deliveries db could not be written (%s)",
                notifier_id, type(exc).__name__,
            )
        return records

    # ── The email about a pause ──────────────────────────────────────

    def _send_pause_emails(self, relays_without_notifier: _RelaysWithoutNotifier) -> None:
        """Tell each owner of the pauses they were not told about. Blocking.

        At most once an hour per owner: the next email covers what came meanwhile.
        """
        now = int(self._clock())
        with connect_console_db() as console_conn, connect_deliveries_db() as deliveries_conn:
            untold: dict[OwnerId, list[PausedNotifierToTell]] = {}
            for owner_id, notifier_id in list_notifiers_paused_by_relayport_of_all_owners(
                console_conn,
            ):
                queue = OwnedTradeQueue(deliveries_conn, owner_id)
                try:
                    row = OwnedNotifiers(console_conn, owner_id).get_notifier(notifier_id)
                except Exception as exc:
                    log.error(
                        "Paused notifier %s could not be read (%s)",
                        notifier_id, type(exc).__name__,
                    )
                    continue
                if row is None or row.relayport_pause is None:
                    continue
                paused_at = to_epoch(row.relayport_pause.paused_at)
                if queue.was_emailed_since(notifier_id, "paused", paused_at):
                    continue
                untold.setdefault(owner_id, []).append(PausedNotifierToTell(
                    notifier_id=notifier_id, name=row.name,
                    failing_since=queue.get_notifier_state(notifier_id).failing_since,
                    paused_at=paused_at, after_days=row.relayport_pause.after_days,
                    waiting_trade_count=queue.count_waiting_trades(notifier_id),
                ))
            for owner_id, paused in untold.items():
                self._tell_owner_of_pauses(
                    owner_id, OwnedTradeQueue(deliveries_conn, owner_id), paused,
                    relays_without_notifier.get(owner_id, {}), now,
                )

    def _tell_owner_of_pauses(
        self,
        owner_id: OwnerId,
        queue: OwnedTradeQueue,
        paused: Sequence[PausedNotifierToTell],
        relays_without_notifier: Mapping[RelayId, frozenset[str]],
        now: int,
    ) -> None:
        if not queue.is_email_due("", "paused", interval_s=PAUSE_EMAIL_INTERVAL_S, now=now):
            return
        paused_ids = {notifier.notifier_id for notifier in paused}
        subject, body = paused_email(paused, relay_ids_without_notifier=sorted(
            relay_id for relay_id, notifier_ids in relays_without_notifier.items()
            if paused_ids & notifier_ids
        ))
        last_paused_at = max(notifier.paused_at for notifier in paused)
        result = alert_owner(
            owner_id, subject=subject, body=body,
            key=f"trade-queue:paused:{owner_id}:{last_paused_at}",
        )
        if result in ("sent", "not_configured"):
            for notifier in paused:
                queue.record_email(notifier.notifier_id, "paused", now=now)
            queue.record_email("", "paused", now=now)
