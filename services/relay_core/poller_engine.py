"""Generic poll engine — broker-agnostic fetch/parse/dedup/notify cycle.

The engine receives callbacks (fetch, parse) via ``PollerConfig`` and handles
all orchestration: timestamp watermarking, dedup, aggregation, notify,
mark-after-notify.  Zero broker knowledge.
"""

import logging
import sqlite3
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from relay_core.context import get_relay
from relay_core.dedup import (
    DEFAULT_RETENTION_DAYS,
    consume_book_trade_keys,
    get_fill_times,
    get_processed_ids,
    get_recently_processed_order_ids,
    mark_book_trade_keys,
    mark_processed_batch,
    mark_with_retries,
    prune,
)
from relay_core.dedup import init_db as _init_dedup_db
from relay_core.env import get_env, get_env_int
from relay_core.fx import enrich_if_enabled
from relay_core.inflight import INFLIGHT_ORDERS
from relay_core.notifier import notify
from relay_core.notifier.audit import log_fills
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.unsent_errors import UNSENT_ERROR_EMAILS
from shared import Fill, RelayName, Trade, aggregate_fills, to_epoch

from .relay_id import RelayId

log = logging.getLogger(__name__)

WATERMARK_KEY_SUFFIX = "last_poll_ts"

# How far the poller's timestamp for an execution may drift from the
# listener's before it is flagged. Same execution, so the true gap is
# seconds; a wrong timezone is off by 30 minutes or more.
TIMESTAMP_MISMATCH_TOLERANCE_S = 300
BRIDGE_SEQ_KEY_SUFFIX = "bridge_last_seq"
BRIDGE_ID_KEY_SUFFIX = "bridge_id"


# ── Poller configuration ─────────────────────────────────────────────


class FetchError(Exception):
    """Raised by a ``PollerConfig.fetch`` callback when the broker fetch fails.

    The message reaches logs and the operator's outage alert verbatim, so
    it must say what failed and why (``"SendRequest failed: [1012] Token
    has expired"``) and must never contain credentials.
    """


class FetchConfigError(FetchError):
    """A fetch failure no retry can fix: the broker rejected the configuration.

    Expired or invalid credentials, an invalid query, an IP restriction.
    The poll loop alerts the operator on the first one instead of waiting
    for ``OUTAGE_ALERT_MINUTES`` of consecutive failures.
    """


@dataclass(frozen=True, slots=True)
class PollerConfig:
    """Everything the generic poll engine needs from a broker adapter.

    *fetch*: callable that returns raw data (XML, JSON, …); raises
        ``FetchError`` on failure — ``FetchConfigError`` when the broker
        rejected the configuration.
    *parse*: callable that turns the raw data into (fills, errors).
    *interval*: seconds between poll cycles.
    """

    fetch: Callable[[], str]
    parse: Callable[[str], tuple[list[Fill], list[str]]]
    interval: int


# ── Relay-agnostic poller env var getters ────────────────────────────


def get_poll_interval(relay_name: RelayName) -> int:
    """Read {RELAY}_POLL_INTERVAL, falling back to POLL_INTERVAL.

    Must be positive — a value of 0 would busy-loop the poll engine, and
    negative values would feed bogus modifiers like ``-(-5) seconds`` into
    SQLite ``datetime()`` calls in the order-level dedup query.
    """
    prefix = f"{relay_name.upper()}_"
    var_name, val = get_env_int("POLL_INTERVAL", prefix, default="600")
    if val <= 0:
        raise SystemExit(f"Invalid {var_name}={val} — must be > 0")
    return val


def is_poller_enabled(relay_name: RelayName) -> bool:
    """Check {RELAY}_POLLER_ENABLED, falling back to POLLER_ENABLED.

    Defaults to True (polling is on unless explicitly disabled).
    """
    prefix = f"{relay_name.upper()}_"
    val = get_env("POLLER_ENABLED", prefix).lower()
    if not val:
        return True
    return val not in ("0", "false", "no")

META_DB_PATH = "/data/meta/relay.db"

# ── SQLite helpers ───────────────────────────────────────────────────

def init_dedup_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open the shared dedup database (cross-relay, WAL mode)."""
    return _init_dedup_db(db_path)


def init_meta_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open the shared metadata database (watermarks for all relays)."""
    path = Path(db_path or META_DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.commit()
    return conn


def _meta_key(relay_id: RelayId, poller_index: int) -> str:
    """Build a namespaced metadata key for timestamp watermark."""
    if poller_index == 0:
        return f"{relay_id}:{WATERMARK_KEY_SUFFIX}"
    return f"{relay_id}:{poller_index}:{WATERMARK_KEY_SUFFIX}"


def get_last_poll_ts(
    meta_conn: sqlite3.Connection, relay_id: RelayId, poller_index: int = 0,
) -> int:
    """Return the last processed trade timestamp as Unix epoch seconds.

    Returns 0 when no watermark is stored OR when the stored value is not
    a valid integer — the latter happens after a format migration (e.g.
    older versions stored ISO strings). A legacy value is silently
    discarded and rewritten by the next successful poll; the dedup layer
    still prevents double-dispatch for already-processed fills.
    """
    key = _meta_key(relay_id, poller_index)
    row = meta_conn.execute(
        "SELECT value FROM metadata WHERE key = ?", (key,),
    ).fetchone()
    if not row:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


def set_last_poll_ts(
    meta_conn: sqlite3.Connection, ts: int, relay_id: RelayId, poller_index: int = 0,
) -> None:
    """Update the last processed trade timestamp (Unix epoch seconds)."""
    key = _meta_key(relay_id, poller_index)
    meta_conn.execute(
        "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
        (key, str(ts)),
    )
    meta_conn.commit()


def get_last_bridge_seq(meta_conn: sqlite3.Connection, relay_id: RelayId) -> int:
    """Return the last delivered bridge WS sequence number, or 0 if unknown."""
    key = f"{relay_id}:{BRIDGE_SEQ_KEY_SUFFIX}"
    row = meta_conn.execute(
        "SELECT value FROM metadata WHERE key = ?", (key,),
    ).fetchone()
    if not row:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


def get_last_bridge_id(meta_conn: sqlite3.Connection, relay_id: RelayId) -> str | None:
    """Return the bridgeId that issued the persisted bridge seq, or None if unknown."""
    key = f"{relay_id}:{BRIDGE_ID_KEY_SUFFIX}"
    row = meta_conn.execute(
        "SELECT value FROM metadata WHERE key = ?", (key,),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def set_bridge_cursor(
    meta_conn: sqlite3.Connection,
    relay_id: RelayId,
    seq: int,
    bridge_id: str | None,
) -> None:
    """Persist the bridge WS resume cursor: last seq + the bridgeId that issued it.

    A seq is only meaningful together with its bridgeId (seq restarts at 1
    whenever the bridge restarts), so both keys are written in a single
    transaction. ``bridge_id=None`` — a bridge that predates bridgeId —
    clears the stored id.
    """
    seq_key = f"{relay_id}:{BRIDGE_SEQ_KEY_SUFFIX}"
    id_key = f"{relay_id}:{BRIDGE_ID_KEY_SUFFIX}"
    meta_conn.execute(
        "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
        (seq_key, str(seq)),
    )
    if bridge_id:
        meta_conn.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
            (id_key, bridge_id),
        )
    else:
        meta_conn.execute("DELETE FROM metadata WHERE key = ?", (id_key,))
    meta_conn.commit()


def _prefix_ids(relay_id: RelayId, exec_ids: list[str]) -> list[str]:
    """Add relay prefix to exec IDs for dedup namespace isolation."""
    return [f"{relay_id}:{eid}" for eid in exec_ids]


def _prefix_id_set(relay_id: RelayId, exec_ids: set[str]) -> set[str]:
    """Add relay prefix to a set of exec IDs."""
    return {f"{relay_id}:{eid}" for eid in exec_ids}


def _strip_prefix(relay_id: RelayId, prefixed_ids: set[str]) -> set[str]:
    """Remove relay prefix from dedup IDs to get original exec IDs."""
    prefix = f"{relay_id}:"
    return {pid[len(prefix):] for pid in prefixed_ids}


def prune_old(dedup_conn: sqlite3.Connection, days: int = DEFAULT_RETENTION_DAYS) -> None:
    prune(dedup_conn, days=days)


# ── Poll cycle ───────────────────────────────────────────────────────

def _check_listener_timestamps(
    relay_log: logging.Logger,
    relay_id: RelayId,
    broker: RelayName,
    dedup_conn: sqlite3.Connection,
    fills: list[Fill],
) -> None:
    """Warn when this poller's fill times disagree with the listener's.

    Both paths can report the same execution under the same exec id. The
    listener's feed is real time, so a gap beyond
    ``TIMESTAMP_MISMATCH_TOLERANCE_S`` means the poller path reads the
    broker's timestamps in the wrong zone — e.g. a wrong
    ``IBKR_ACCOUNT_TIMEZONE``, since IBKR Flex times carry none.
    *broker* gives the prefix of the env variable the warning names.
    Diagnostic only: logs, never raises, never blocks the poll.
    """
    try:
        listener_times = get_fill_times(
            dedup_conn, _prefix_id_set(relay_id, {f.execId for f in fills}),
        )
        offsets = [
            to_epoch(f.timestamp) - listener_times[key]
            for f in fills
            if (key := f"{relay_id}:{f.execId}") in listener_times
        ]
    except (sqlite3.Error, ValueError):
        relay_log.exception("Timestamp cross-check against the listener failed — skipped")
        return
    mismatched = [o for o in offsets if abs(o) > TIMESTAMP_MISMATCH_TOLERANCE_S]
    if not mismatched:
        return
    relay_log.warning(
        "Timestamp mismatch: %d of %d fill(s) the listener also delivered are"
        " %+.2f h off on this poller (median) — its broker timestamps are"
        " probably read in the wrong timezone; check %s_ACCOUNT_TIMEZONE",
        len(mismatched), len(offsets), statistics.median(mismatched) / 3600,
        broker.upper(),
    )


def poll_once(
    relay_id: RelayId,
    poller_index: int = 0,
    dedup_conn: sqlite3.Connection | None = None,
    meta_conn: sqlite3.Connection | None = None,
    debug: bool = False,
    replay: int = 0,
) -> list[Trade]:
    """Run a single poll cycle. Returns list of new aggregated trades.

    Resolves ``PollerConfig``, notifiers, and retry config from the relay
    context via ``relay_id``.

    Raises:
        FetchError: The broker fetch failed — nothing was parsed or sent.
        NotificationError: Every notifier failed — nothing was marked.
        RetryNotQueuedError: A notifier failed, another succeeded, and the
            retry could not be queued in the deliveries db — nothing was
            marked.
        TradesNotQueuedError: The trades could not be committed to the
            trade queue — nothing was marked.
    """
    close_dedup = dedup_conn is None
    close_meta = meta_conn is None
    if dedup_conn is None:
        dedup_conn = init_dedup_db()
    if meta_conn is None:
        meta_conn = init_meta_db()

    relay = get_relay(relay_id)
    config = relay.poller_configs[poller_index]
    notifiers = relay.notifiers
    paused_notifiers = relay.paused_notifiers
    notify_retries = relay.notify_retries
    notify_retry_delay_ms = relay.notify_retry_delay_ms

    relay_log = logging.getLogger(f"poller.{relay_id}")
    if poller_index > 0:
        relay_log = logging.getLogger(f"poller.{relay_id}.{poller_index}")

    try:
        relay_log.info("Polling...")
        raw_data = config.fetch()

        all_fills, parse_errors = config.parse(raw_data)
        relay_log.info("Parsed %d individual fill(s)", len(all_fills))
        _check_listener_timestamps(relay_log, relay_id, relay.broker, dedup_conn, all_fills)

        if parse_errors:
            for err in parse_errors:
                relay_log.warning("Parse: %s", err)

        if debug:
            print(f"--- Raw data ({relay_id}) ---")
            print(raw_data)
            print(f"--- End raw data ({relay_id}) ---")

        if all_fills:
            fill_times = [f.timestamp for f in all_fills]
            relay_log.info("Trade time range: %s to %s", min(fill_times), max(fill_times))
            # At debug: a report holds every fill of its period, so these lines
            # repeat on each cycle, and an execution id is not for the info log.
            for f in all_fills:
                relay_log.debug(
                    "  Fill: %s %s dedup=%s timestamp=%s",
                    f.side, f.symbol, f.execId, f.timestamp,
                )

        # Always show a sample of the first aggregated trade for debugging
        all_trades = aggregate_fills(all_fills)
        if all_trades:
            relay_log.debug(
                "Sample trade (first):\n%s",
                all_trades[0].model_dump_json(indent=2, exclude={"raw"}),
            )

        # Pre-filter by timestamp watermark to reduce dedup work. The
        # watermark is stored as Unix epoch seconds (format-stable across
        # wire-format changes); fill timestamps are canonical ISO strings
        # converted to epoch on the fly for comparison.
        last_ts = get_last_poll_ts(meta_conn, relay_id, poller_index)
        if last_ts:
            candidates = [f for f in all_fills if to_epoch(f.timestamp) >= last_ts]
            relay_log.info(
                "Timestamp pre-filter: %d -> %d candidate(s) (watermark: %s)",
                len(all_fills), len(candidates), last_ts,
            )
            if len(candidates) < len(all_fills):
                filtered = [f for f in all_fills if to_epoch(f.timestamp) < last_ts]
                # At debug: the same fills are filtered out on each cycle. The
                # line above counts them at info.
                for f in filtered:
                    relay_log.debug(
                        "  Filtered out: %s %s timestamp=%s < watermark %d",
                        f.side, f.symbol, f.timestamp, last_ts,
                    )
        else:
            candidates = all_fills
            relay_log.info("No timestamp watermark — processing all %d fill(s)", len(candidates))

        # Audit log before dedup so duplicates are visible in the log.
        log_fills(relay_id, candidates)

        # Dedup remaining candidates against stored exec IDs (prefixed by relay id)
        candidate_ids = {f.execId for f in candidates}
        prefixed_candidates = _prefix_id_set(relay_id, candidate_ids)
        already_seen_prefixed = get_processed_ids(dedup_conn, prefixed_candidates)
        already_seen = _strip_prefix(relay_id, already_seen_prefixed)
        new_fills = [f for f in candidates if f.execId not in already_seen]

        # Order-level dedup. Catches the case where the broker emits a
        # different identifier on the REST path than the WS path for the
        # same fill (e.g. Kraken multi-match orders: WS sends per-match
        # exec_ids; REST returns one consolidated txid that matches none
        # of them). The listener writes the orderId alongside its
        # exec_ids; here we drop any candidate whose orderId was
        # processed recently by the listener.
        if new_fills:
            order_ids = {f.orderId for f in new_fills}
            window = 2 * config.interval
            recently_done = get_recently_processed_order_ids(
                dedup_conn, relay_id, order_ids, within_seconds=window,
            )
            if recently_done:
                skipped = [f for f in new_fills if f.orderId in recently_done]
                new_fills = [
                    f for f in new_fills if f.orderId not in recently_done
                ]
                for f in skipped:
                    relay_log.info(
                        "  Order-dedup: %s %s orderId=%s "
                        "(listener already notified within %ds)",
                        f.side, f.symbol, f.orderId, window,
                    )

        # In-flight deferral: the listener registers orderIds while its
        # notify is in progress (nothing marked yet — mark-after-notify).
        # Sending those fills now would race the listener into a duplicate
        # webhook; defer them and let the next cycle resolve either way
        # (listener succeeded → dedup skips; failed → poller delivers).
        # Runs before the book-trade consume so a deferred fill has no
        # side effects this cycle — its key consumption (a one-shot
        # DELETE) waits until the listener's outcome is known.
        deferred_fills: list[Fill] = []
        if new_fills:
            in_flight = INFLIGHT_ORDERS.intersect(
                relay_id, {f.orderId for f in new_fills},
            )
            if in_flight:
                deferred_fills = [f for f in new_fills if f.orderId in in_flight]
                new_fills = [f for f in new_fills if f.orderId not in in_flight]
                for f in deferred_fills:
                    relay_log.info(
                        "  In-flight: %s %s orderId=%s "
                        "(listener notify in progress — deferred to next cycle)",
                        f.side, f.symbol, f.orderId,
                    )

        # Book-trade cross-path dedup: fills the broker books outside
        # normal execution flow (assignment/exercise/expiry) carry
        # disjoint identifiers on the two paths, so they are reconciled
        # by economic key instead. Consumed fills were already notified
        # by the listener; they are exec-marked inside the consume call
        # (documented mark-after-notify exception — see relay_core.dedup).
        bt_keys: dict[str, str] = {}
        if relay.book_trade_key is not None:
            bt_keys = {
                f.execId: key
                for f in new_fills
                if (key := relay.book_trade_key(f)) is not None
            }
        if bt_keys:
            consumed_ids = consume_book_trade_keys(
                dedup_conn, relay_id, "poll", list(bt_keys.items()),
            )
            if consumed_ids:
                # Keys embed the account id — log symbol/side/volume only.
                for f in new_fills:
                    if f.execId in consumed_ids:
                        relay_log.info(
                            "  Book-trade dedup: %s %s vol=%s"
                            " (already notified via listener)",
                            f.side, f.symbol, f.volume,
                        )
                new_fills = [f for f in new_fills if f.execId not in consumed_ids]

        relay_log.info("%d new fill(s) after dedup", len(new_fills))

        if not new_fills:
            # Nothing to mark here, so the email can come first.
            UNSENT_ERROR_EMAILS.tell_owner(
                parse_errors, notifiers, relay_id=relay_id, owner_id=relay.owner_id,
            )
            if replay and all_fills:
                sorted_fills = sorted(all_fills, key=lambda f: f.timestamp, reverse=True)
                replay_fills = sorted_fills[:replay]
                trades = aggregate_fills(replay_fills)
                trades = enrich_if_enabled(trades, parse_errors)
                relay_log.info(
                    "Replay mode: resending %d fill(s) as %d trade(s)",
                    len(replay_fills), len(trades),
                )
                # Notifier-dispatch contract: chronological order regardless
                # of source grouping (e.g. IBKR Flex groups by symbol).
                trades.sort(key=lambda t: t.timestamp)
                # Not recorded in the deliveries db: a replay re-sends on
                # purpose, and a recorded row would hold back a notifier that
                # already has this delivery. A queued notifier is told that
                # it is a replay, and takes the trades once more.
                notify(
                    notifiers,
                    WebhookPayloadTrades(
                        broker=relay.broker, relayId=relay.id,
                        data=trades, errors=parse_errors,
                    ),
                    retries=notify_retries,
                    retry_delay_ms=notify_retry_delay_ms,
                    relay_id=relay_id,
                    owner_id=relay.owner_id,
                    send_kind="replay",
                )
                return trades
            relay_log.info("No new fills")
            return []

        # Aggregate only the NEW fills by order
        trades = aggregate_fills(new_fills)
        trades = enrich_if_enabled(trades, parse_errors)
        relay_log.info("Aggregated into %d trade(s)", len(trades))

        for trade in trades:
            relay_log.info(
                "New trade: %s %s %s @ price %s (vol %s, %d fill(s))",
                trade.side, trade.symbol, trade.orderId,
                trade.price, trade.volume, trade.fillCount,
            )

        # Notifier-dispatch contract: chronological order regardless of
        # source grouping (e.g. IBKR Flex groups by symbol).
        trades.sort(key=lambda t: t.timestamp)

        # Send a single webhook with all trades. With delivery recording on,
        # returning normally means every notifier either received the
        # payload or has a committed deliveries db row that owes it a retry.
        notify(
            notifiers,
            WebhookPayloadTrades(
                broker=relay.broker, relayId=relay.id,
                data=trades, errors=parse_errors,
            ),
            retries=notify_retries,
            retry_delay_ms=notify_retry_delay_ms,
            relay_id=relay_id,
            owner_id=relay.owner_id,
            record_deliveries=relay.records_deliveries,
            paused_notifiers=paused_notifiers,
        )

        # Mark all fills as processed after successful webhook (prefixed)
        all_new_ids = [did for t in trades for did in t.execIds]
        prefixed_ids = _prefix_ids(relay_id, all_new_ids)
        mark_with_retries(dedup_conn, lambda: mark_processed_batch(dedup_conn, prefixed_ids))
        if bt_keys:
            new_book_trade_keys = [bt_keys[f.execId] for f in new_fills if f.execId in bt_keys]
            mark_with_retries(dedup_conn, lambda: mark_book_trade_keys(
                dedup_conn, relay_id, "poll", new_book_trade_keys,
            ))

        # Update timestamp watermark to the latest trade time (stored as
        # epoch int; logged with the human-readable ISO source for context).
        # Deferred in-flight fills cap the watermark: the pre-filter keeps
        # fills with timestamp >= watermark, so advancing past a deferred
        # fill would silently drop it if the listener's notify then fails.
        # Deferred fills passed the pre-filter, so the cap never regresses.
        latest_fill = max(new_fills, key=lambda f: to_epoch(f.timestamp))
        max_ts = to_epoch(latest_fill.timestamp)
        if deferred_fills:
            max_ts = min(
                max_ts, min(to_epoch(f.timestamp) for f in deferred_fills),
            )
        set_last_poll_ts(meta_conn, max_ts, relay_id, poller_index)
        relay_log.info(
            "Updated timestamp watermark to %d (%s)", max_ts, latest_fill.timestamp,
        )

        relay_log.info("Sent 1 webhook with %d trade(s)", len(trades))
        UNSENT_ERROR_EMAILS.tell_owner(
            parse_errors, notifiers, relay_id=relay_id, owner_id=relay.owner_id,
        )
        return trades
    finally:
        if close_dedup:
            dedup_conn.close()
        if close_meta:
            meta_conn.close()
