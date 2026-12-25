"""IBKR relay adapter — single-file broker integration.

Wires IBKR Flex polling and ibkr_bridge WebSocket listening into the
generic ``relay_core`` engines.  All IBKR-specific logic lives here:
env var getters, Flex fetch, XML parsing, WS envelope mapping.
"""

import asyncio
import json
import logging
import os
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any, Literal, cast
from urllib.parse import urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import aiohttp
from pydantic import TypeAdapter, ValidationError

from relay_core import (
    BaseNotifier,
    BrokerRelay,
    ListenerConfig,
    OnMessageResult,
    PollerConfig,
    RelayId,
    StartupContext,
    get_debounce_ms,
    get_max_fill_age_s,
    get_poll_interval,
    get_retry_delays_s,
    is_listener_enabled,
    is_poller_enabled,
)
from relay_core.poller_engine import (
    META_DB_PATH,
    get_last_bridge_id,
    get_last_bridge_seq,
    init_meta_db,
    set_bridge_cursor,
)
from shared import (
    BuySell,
    Fill,
    OptionContract,
    Source,
    normalize_timestamp,
    parse_timezone,
)

from .bridge_models import WsContract, WsEnvelope, WsFillEnvelope
from .flex_fetch import RedactTokenFilter, fetch_flex_report
from .flex_parser import parse_fills
from .timestamps import bridge_to_iso, flex_date_to_iso
from .utilities import normalize_asset_class

log = logging.getLogger("relays.ibkr")

# WsEnvelope is a discriminated union (TypeAlias), so we need a TypeAdapter
# to validate raw dicts against it. Pydantic routes the dict to the right
# concrete branch based on its ``type`` field.
_WS_ENVELOPE_ADAPTER: TypeAdapter[WsEnvelope] = TypeAdapter(WsEnvelope)


# ── Env var getters (IBKR-specific) ─────────────────────────────────

def _get_flex_token(suffix: str = "") -> str | None:
    key = f"IBKR_FLEX_TOKEN{suffix}"
    return os.environ.get(key, "").strip() or None


def _get_flex_query_id(suffix: str = "") -> str | None:
    key = f"IBKR_FLEX_QUERY_ID{suffix}"
    return os.environ.get(key, "").strip() or None


def _get_flex_lookback_days() -> int | None:
    """Optional override for the Flex query's saved Period.

    When set, ``SendRequest`` is called with the documented ``p`` URL
    param so IBKR returns the last N calendar days regardless of how
    the query is configured server-side.  IBKR caps the override at
    365 days; values outside ``[1, 365]`` raise ``SystemExit`` at boot.

    Returning ``None`` (var unset) lets the saved query Period apply.
    """
    raw = os.environ.get("IBKR_FLEX_LOOKBACK_DAYS", "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(
            f"Invalid IBKR_FLEX_LOOKBACK_DAYS={raw!r} — must be an integer"
        ) from None
    if value < 1 or value > 365:
        raise SystemExit(
            f"Invalid IBKR_FLEX_LOOKBACK_DAYS={raw!r} — must be between 1 and 365"
        )
    return value


def _get_bridge_ws_url() -> str:
    key = "IBKR_BRIDGE_WS_URL"
    val = os.environ.get(key, "").strip()
    if not val:
        raise SystemExit(f"{key} must be set")
    return val


def _get_bridge_health_url() -> str:
    """Read IBKR_BRIDGE_HEALTH_URL, defaulting to ``/health`` on the WS URL's host.

    The default fits the in-network URL (``ws://bridge:5000/...`` →
    ``http://bridge:5000/health``). Behind Caddy the bridge's health route
    is ``/ibkr/health``, so a public WS URL needs this set explicitly.
    """
    key = "IBKR_BRIDGE_HEALTH_URL"
    val = os.environ.get(key, "").strip()
    if val:
        parts = urlsplit(val)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise SystemExit(f"Invalid {key}={val!r} — must be an http(s):// URL")
        return val
    ws = urlsplit(_get_bridge_ws_url())
    scheme = {"ws": "http", "wss": "https"}.get(ws.scheme)
    if scheme is None or not ws.netloc:
        raise SystemExit(
            f"Cannot derive {key} from IBKR_BRIDGE_WS_URL (scheme {ws.scheme!r}) "
            f"— set {key} explicitly"
        )
    return urlunsplit((scheme, ws.netloc, "/health", "", ""))


def _get_bridge_api_token() -> str:
    key = "IBKR_BRIDGE_API_TOKEN"
    val = os.environ.get(key, "").strip()
    if not val:
        raise SystemExit(f"{key} must be set")
    return val


def _is_exec_events_enabled() -> bool:
    val = os.environ.get("IBKR_LISTENER_EXEC_EVENTS_ENABLED", "false").strip().lower()
    return val not in ("0", "false", "no", "")


def _get_account_timezone() -> ZoneInfo | None:
    """Return the IANA tz of IBKR's naive timestamps, or None when unset.

    Flex writes execution times with no tz label, and IBKR does not
    document which zone it uses. On the one account verified (US-listed
    instruments) it was US Eastern on every exchange, but other accounts
    (regions, IBKR entities) may differ — so there is no safe default:
    ``_build_poller_configs`` requires the value whenever Flex polling is
    configured. Bridge timestamps carry their own UTC offset and do not
    need it.

    Validated fail-fast at boot: an invalid value raises ``SystemExit``.
    """
    raw = os.environ.get("IBKR_ACCOUNT_TIMEZONE", "").strip()
    if not raw:
        return None
    try:
        return parse_timezone(raw)
    except ValueError as exc:
        raise SystemExit(
            f"Invalid IBKR_ACCOUNT_TIMEZONE={raw!r} — must be a valid IANA"
            f" timezone (e.g. America/New_York, Europe/Zurich, UTC): {exc}"
        ) from None


# ── Flex poller adapter ──────────────────────────────────────────────

def _build_fetch(
    flex_token: str, flex_query_id: str, lookback_days: int | None,
) -> Callable[[], str]:
    """Return a fetch callable for the generic poller engine."""

    def fetch() -> str:
        return fetch_flex_report(
            flex_token=flex_token,
            flex_query_id=flex_query_id,
            lookback_days=lookback_days,
        )

    return fetch


def _build_parse(tz: ZoneInfo) -> Callable[[str], tuple[list[Fill], list[str]]]:
    """Bind the IBKR account timezone into the Flex parser callback."""
    def parse(xml: str) -> tuple[list[Fill], list[str]]:
        return parse_fills(xml, tz=tz)
    return parse


_TIMEZONE_REQUIRED = (
    "IBKR_ACCOUNT_TIMEZONE must be set when Flex polling is configured. Flex"
    " reports execution times without a timezone and IBKR does not document"
    " which one: on the account verified so far (US-listed instruments) it was"
    " US Eastern, i.e. America/New_York. Confirm it for your account (README:"
    " 'Verifying IBKR_ACCOUNT_TIMEZONE') and set the IANA zone in .env.relays."
)


def _build_poller_configs(tz: ZoneInfo | None) -> list[PollerConfig]:
    """Build PollerConfig(s) from env vars.

    Detects IBKR_FLEX_QUERY_ID_2 etc. for multi-account support.
    Returns an empty list when polling is disabled or no Flex
    credentials are configured (listener-only mode).

    Raises:
        SystemExit: When any Flex credential is set but *tz* is None —
            a guessed timezone would silently shift every polled fill.
    """
    if not is_poller_enabled("ibkr"):
        return []
    if not (_get_flex_token() or _get_flex_query_id() or _get_flex_query_id("_2")):
        return []
    if tz is None:
        raise SystemExit(_TIMEZONE_REQUIRED)

    configs: list[PollerConfig] = []
    interval = get_poll_interval("ibkr")
    if interval < 420:
        log.warning(
            "IBKR poll interval is %ds — IBKR's Flex Web Service is limited to"
            " 10 requests per minute per token (shared across query IDs). Values"
            " below 420s (7 min) leave little headroom for retries and risk"
            " ErrorCode 1018 (too many requests).",
            interval,
        )
    parse = _build_parse(tz)
    lookback_days = _get_flex_lookback_days()

    # Primary poller — optional (both must be set, or both unset)
    token = _get_flex_token()
    query_id = _get_flex_query_id()
    if token and query_id:
        configs.append(PollerConfig(
            fetch=_build_fetch(token, query_id, lookback_days),
            parse=parse,
            interval=interval,
        ))
    elif token or query_id:
        missing = "IBKR_FLEX_QUERY_ID" if token else "IBKR_FLEX_TOKEN"
        raise SystemExit(
            f"IBKR poller partially configured — {missing} must be set"
        )

    # Secondary poller (_2 suffix) — only IBKR_FLEX_QUERY_ID_2 is required;
    # IBKR_FLEX_TOKEN_2 falls back to the primary token.
    query_2 = _get_flex_query_id("_2")
    if query_2:
        token_2 = _get_flex_token("_2") or token
        if not token_2:
            raise SystemExit(
                "IBKR_FLEX_QUERY_ID_2 is set but no token available"
                " — set IBKR_FLEX_TOKEN_2 or IBKR_FLEX_TOKEN"
            )
        configs.append(PollerConfig(
            fetch=_build_fetch(token_2, query_2, lookback_days),
            parse=parse,
            interval=interval,
        ))

    return configs


# ── Bridge WS listener adapter ──────────────────────────────────────

# Side mapping (financial enum — never assume a default)
_SIDE_MAP: dict[str, BuySell] = {
    "BOT": BuySell.BUY,
    "SLD": BuySell.SELL,
}


def _map_fill(envelope: WsFillEnvelope, tz: ZoneInfo) -> Fill:
    """Map a WsFillEnvelope to a relay Fill model.

    Raises ``ValueError`` describing why the fill was skipped if:
    - The execution ``execId`` is empty.
    - The execution is a combo summary (``secType == "BAG"``).
    - The execution side is not ``"BOT"`` or ``"SLD"``.
    - The execution time cannot be parsed.
    - For options: the ``localSymbol`` is empty, or the contract
      ``multiplier`` is not a positive integer.

    *tz* is the IANA timezone to interpret IBKR's naive timestamps in.
    """
    ex = envelope.fill.execution
    contract = envelope.fill.contract
    cr = envelope.fill.commissionReport

    exec_id = ex.execId.strip()
    if not exec_id:
        raise ValueError(
            f"Empty execId in envelope seq={envelope.seq} type={envelope.type!r}"
            f" symbol={contract.symbol!r}"
        )

    # IBKR reports a synthetic "combo summary" execution (secType="BAG") for
    # multi-leg orders — under the underlying symbol, with zero commission and
    # the parent order's permId (which we map to Fill.orderId). It is not a
    # tradeable leg: the real legs arrive as their own executions. Skip it so
    # it neither fires a phantom underlying-symbol webhook nor shares an
    # orderId with the legs (which would merge them in aggregate_fills).
    if contract.secType == "BAG":
        raise ValueError(
            f"Skipping combo (BAG) summary execution execId={exec_id!r}"
            f" underlying={contract.symbol!r} — legs are reported separately"
        )

    # Financial enum — never assume a default for buy/sell side.
    side = _SIDE_MAP.get(ex.side)
    if side is None:
        raise ValueError(
            f"Unknown execution side {ex.side!r} for execId={exec_id!r}"
        )

    try:
        ts = normalize_timestamp(bridge_to_iso(ex.time), assume_tz=tz)
    except ValueError as exc:
        raise ValueError(
            f"Bad execution time {ex.time!r} for execId={exec_id!r}: {exc}"
        ) from exc

    source = cast(Source, envelope.type)
    currency = contract.currency.strip().upper() or None
    asset_class = normalize_asset_class(contract.secType)

    # symbol / option resolution.  ib_async populates Contract.symbol with
    # the underlying ticker for every secType (so for OPT it's e.g. "TSLA",
    # not the option contract).  The OCC option ticker lives on
    # Contract.localSymbol — IBKR pads the underlying to 6 chars with spaces
    # (e.g. "TSLA  281215C00350000"). Spaces are stripped so the symbol is
    # URL-friendly (e.g. "TSLA281215C00350000").
    # Mirror Flex's convention: Fill.symbol = full instrument identifier,
    # Fill.option = nested OptionContract for derivatives, None otherwise.
    option: OptionContract | None
    multiplier: int
    if asset_class == "option":
        symbol = contract.localSymbol.strip().replace(" ", "")
        if not symbol:
            raise ValueError(
                f"Empty localSymbol for option execId={exec_id!r}"
                f" underlying={contract.symbol!r} — cannot identify the contract"
            )
        option = _build_option_contract(contract, exec_id)
        try:
            multiplier = int(contract.multiplier)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"Non-integer contract multiplier {contract.multiplier!r}"
                f" for option execId={exec_id!r}"
            ) from exc
        if multiplier <= 0:
            raise ValueError(
                f"Non-positive contract multiplier {multiplier} for option execId={exec_id!r}"
            )
    else:
        symbol = contract.symbol
        option = None
        multiplier = 1

    return Fill(
        execId=exec_id,
        orderId=str(ex.permId),
        symbol=symbol,
        assetClass=asset_class,
        side=side,
        orderType=None,  # WS events don't carry order type info
        price=ex.price,
        # ib_async reports `shares` as an unsigned magnitude with direction
        # only on `ex.side`; both fields are re-signed by Fill.
        volume=ex.shares,
        cost=ex.price * ex.shares * multiplier,
        fee=abs(cr.commission),  # Always positive (amount paid)
        timestamp=ts,
        source=source,
        currency=currency,
        option=option,
        raw=envelope.model_dump(),
    )


# Bridge ``Contract.right`` values → OptionContract.type literals.
# ib_async accepts either single-letter or spelled-out forms.
_OPT_RIGHT_MAP: dict[str, Literal["call", "put"]] = {
    "C": "call",
    "CALL": "call",
    "P": "put",
    "PUT": "put",
}


def _build_option_contract(contract: WsContract, exec_id: str) -> OptionContract:
    """Assemble an :class:`OptionContract` from a bridge ``WsContract``.

    Raises :class:`ValueError` (caller maps this to an OnMessageResult error)
    when any required option field is missing or invalid — emitting an
    option fill with incomplete metadata produces a webhook payload that
    consumers can't reliably interpret.
    """
    root_symbol = contract.symbol.strip()
    if not root_symbol:
        raise ValueError(
            f"Empty Contract.symbol on option execId={exec_id!r}"
            f" — cannot identify the underlying"
        )

    if contract.strike <= 0:
        raise ValueError(
            f"Non-positive Contract.strike {contract.strike!r} on option"
            f" execId={exec_id!r}"
        )

    expiry_raw = contract.lastTradeDateOrContractMonth.strip()
    if not expiry_raw:
        raise ValueError(
            f"Empty lastTradeDateOrContractMonth on option execId={exec_id!r}"
        )
    try:
        expiry_iso = flex_date_to_iso(expiry_raw)
    except ValueError as exc:
        raise ValueError(
            f"Bad lastTradeDateOrContractMonth {expiry_raw!r} on option"
            f" execId={exec_id!r}: {exc}"
        ) from exc

    right_upper = contract.right.strip().upper()
    opt_type = _OPT_RIGHT_MAP.get(right_upper)
    if opt_type is None:
        raise ValueError(
            f"Unknown Contract.right {contract.right!r} on option"
            f" execId={exec_id!r}"
        )

    return OptionContract(
        rootSymbol=root_symbol,
        strike=contract.strike,
        expiryDate=expiry_iso,
        type=opt_type,
    )


# ── Book-trade classification (cross-path dedup) ────────────────────

# Flex codes marking fills that IBKR books outside normal execution flow:
# A (assignment), Ex (exercise), Ep (expired), AEx (auto-exercise),
# MEx (manual exercise), GEA (expiration/assignment from offsetting
# positions). Matched as exact tokens after splitting on ";" — substring
# matching would confuse e.g. "A" with "Adj"/"Al"/"Aw" or "Ex" with "AEx".
_BOOK_TRADE_CODES: frozenset[str] = frozenset({"A", "Ex", "Ep", "AEx", "MEx", "GEA"})


def _is_flex_book_trade(raw: dict[str, Any]) -> bool:
    """True when a Flex row is a book trade (assignment/exercise/expiry).

    Primary marker: ``transactionType="BookTrade"`` (verified on live
    assignment rows; normal fills carry ``ExchTrade``). Fallback: exact
    book-trade code tokens in ``notes`` (Activity Flex) or ``code``
    (Trade Confirmation). Both are user-selected query columns — when a
    query omits them, classification fails open to a duplicate webhook.
    """
    if str(raw.get("transactionType", "")).strip() == "BookTrade":
        return True
    joined = f"{raw.get('notes', '')};{raw.get('code', '')}"
    tokens = {token.strip() for token in joined.split(";") if token.strip()}
    return bool(tokens & _BOOK_TRADE_CODES)


def _book_trade_key(fill: Fill) -> str | None:
    """Economic key for book-trade fills; None for every other fill.

    Book trades reach the relay through both paths with disjoint
    identifiers, so the engines reconcile them on this key instead (see
    ``relay_core.dedup``). The key is account-scoped — without the
    account, two accounts assigned on the same contract the same night
    would consume each other's keys. It embeds the account id and must
    therefore never be logged.

    A classified fill whose account cannot be resolved returns None
    (fail open to a duplicate) rather than building an account-blind key.
    """
    if fill.source == "flex":
        if not _is_flex_book_trade(fill.raw):
            return None
        account = str(fill.raw.get("accountId", "")).strip()
    else:
        # Bridge WS fill — raw is the WsFillEnvelope dump. isBookTrade is
        # set by ibkr_bridge for reconciled executions that never got a
        # CommissionReport; envelopes from older bridge versions lack
        # the field and are never classified.
        if not fill.raw.get("isBookTrade"):
            return None
        execution = fill.raw.get("fill", {}).get("execution", {})
        account = str(execution.get("acctNumber", "")).strip()
    if not account:
        return None
    return (
        f"{account}|{fill.symbol}|{fill.side.value}"
        f"|{abs(fill.volume):.10g}|{fill.price:.10g}"
    )


def _event_filter(data: dict[str, Any]) -> bool:
    """Return True for events the IBKR adapter handles."""
    event_type = data.get("type")

    # Status events — log only
    if event_type in ("connected", "disconnected"):
        log.info("Bridge status: %s", event_type)
        return False

    if event_type not in ("execDetailsEvent", "commissionReportEvent"):
        log.warning("Unrecognized event type: %s", event_type)
        return False

    return True


def _on_message_factory(
    exec_events_enabled: bool, tz: ZoneInfo,
) -> Callable[[dict[str, Any]], Awaitable[list[OnMessageResult]]]:
    """Build an on_message callback with exec_events_enabled baked in."""
    async def handler(
        data: dict[str, Any],
    ) -> list[OnMessageResult]:
        event_type = data.get("type")

        try:
            envelope = _WS_ENVELOPE_ADAPTER.validate_python(data)
        except ValidationError as exc:
            sanitized = "; ".join(
                f"{'.'.join(str(loc) for loc in e['loc'])}: {e['msg']}"
                for e in exc.errors(include_input=False, include_url=False)
            )
            log.error("Failed to validate IBKR WsEnvelope (type=%r): %s", event_type, sanitized)
            return [OnMessageResult(error=f"Invalid IBKR envelope (type={event_type!r})")]

        # _event_filter has already discarded status envelopes, so by the
        # time we reach the on_message handler we should always be on the
        # fill branch. Defensive check keeps the type narrowing explicit.
        if not isinstance(envelope, WsFillEnvelope):
            log.warning(
                "Status envelope reached on_message (type=%r) — _event_filter"
                " should have filtered it out",
                event_type,
            )
            return []

        try:
            fill = _map_fill(envelope, tz)
        except ValueError as exc:
            return [OnMessageResult(error=str(exc))]

        if envelope.type == "execDetailsEvent":
            if not exec_events_enabled:
                log.debug("Skipping execDetailsEvent (disabled)")
                return []
            return [OnMessageResult(fill=fill, mark=False)]

        # commissionReportEvent — full dedup pipeline
        return [OnMessageResult(fill=fill, mark=True)]

    return handler


# Bridge WS resume cursor: (last seq received, bridgeId that issued it).
BridgeCursor = tuple[int, str | None]


def _advance_bridge_cursor(cursor: BridgeCursor, data: object) -> BridgeCursor | None:
    """Return the cursor after receiving event *data*, or None if unchanged.

    ibkr_bridge restarts ``seq`` at 1 in every process and stamps each
    event with a per-process ``bridgeId``. An event from a different
    bridgeId therefore resets the cursor to that event's seq even though
    it is lower — otherwise a stale high seq would make every later
    reconnect ask the new bridge for events it will never number that
    high. Events without a bridgeId (bridges that predate it) only ever
    move seq forward.
    """
    if not isinstance(data, dict):
        return None
    seq = data.get("seq")
    if not isinstance(seq, int):
        return None
    raw_id = data.get("bridgeId")
    bridge_id = raw_id if isinstance(raw_id, str) and raw_id else None
    last_seq, last_id = cursor
    if bridge_id is not None and bridge_id != last_id:
        return seq, bridge_id
    if seq > last_seq:
        return seq, last_id
    return None


def _resume_query(cursor: BridgeCursor) -> str:
    """Query string asking the bridge to replay what follows *cursor* ("" for none).

    Without ``last_seq`` the bridge replays nothing (live events only).
    """
    last_seq, bridge_id = cursor
    if last_seq <= 0:
        return ""
    params: dict[str, str | int] = {"last_seq": last_seq}
    if bridge_id is not None:
        params["bridge_id"] = bridge_id
    return urlencode(params)


def _persist_bridge_cursor(relay_id: RelayId, db_path: str, cursor: BridgeCursor) -> None:
    """Write the bridge cursor using a fresh thread-local connection.

    Called exclusively inside ``asyncio.to_thread`` so each invocation owns
    its connection — no cross-thread sharing of sqlite3.Connection objects.
    Persistence is best-effort: a transient write failure is logged as a
    warning and the cursor falls back to in-memory tracking for that message.
    """
    seq, bridge_id = cursor
    try:
        conn = sqlite3.connect(db_path)
        try:
            set_bridge_cursor(conn, relay_id, seq, bridge_id)
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as exc:
        log.warning(
            "[%s] Failed to persist bridge seq=%d: %s — tracking in-memory only",
            relay_id, seq, exc,
        )


def _build_connect(
    ws_url: str,
    api_token: str,
    *,
    relay_id: RelayId,
    meta_db_path: str | None = None,
) -> Callable[[aiohttp.ClientSession], Awaitable[aiohttp.ClientWebSocketResponse]]:
    """Build a connect callback that opens an authenticated WS connection.

    *relay_id* is what the persisted cursor is keyed on: two relays on this
    broker each resume from their own position.

    Tracks the bridge cursor (``last_seq`` + ``bridgeId``) across reconnects
    AND across process restarts. On startup the persisted cursor is read
    from the meta DB (if supplied) and sent back on every connect, so the
    bridge replays exactly the events the relay missed — and, when the
    bridgeId no longer matches (the bridge restarted), everything the new
    bridge process has emitted.
    """
    cursor: BridgeCursor = (0, None)
    if meta_db_path is not None:
        try:
            conn = sqlite3.connect(meta_db_path)
            try:
                cursor = (
                    get_last_bridge_seq(conn, relay_id),
                    get_last_bridge_id(conn, relay_id),
                )
            finally:
                conn.close()
        except (OSError, sqlite3.Error) as exc:
            log.warning(
                "[%s] Could not read persisted bridge seq — starting from 0: %s", relay_id, exc,
            )
    if cursor[0] > 0:
        log.info("[%s] Resuming bridge WS from persisted last_seq=%d", relay_id, cursor[0])
    state = {"cursor": cursor}

    async def connect(
        session: aiohttp.ClientSession,
    ) -> aiohttp.ClientWebSocketResponse:
        url = ws_url
        query = _resume_query(state["cursor"])
        if query:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{query}"

        headers = {"Authorization": f"Bearer {api_token}"}
        log.debug("[ibkr] WS URL: %s", url)
        ws = await session.ws_connect(url, headers=headers, heartbeat=30.0)

        # Wrap the original receive method to track the cursor.
        _orig_receive = ws.receive

        async def _tracking_receive() -> aiohttp.WSMessage:
            msg = await _orig_receive()
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except (ValueError, TypeError) as exc:
                    log.debug("[ibkr] Could not parse seq from WS message: %s", exc)
                    return msg
                advanced = _advance_bridge_cursor(state["cursor"], data)
                if advanced is not None:
                    if advanced[1] != state["cursor"][1]:
                        log.info(
                            "[ibkr] Bridge process changed (new bridgeId) — "
                            "tracking its seq from %d", advanced[0],
                        )
                    state["cursor"] = advanced
                    if meta_db_path is not None:
                        # Persist off the event loop — each to_thread call
                        # opens its own connection so no connection is shared
                        # across threads.
                        await asyncio.to_thread(
                            _persist_bridge_cursor, relay_id, meta_db_path, advanced,
                        )
            return msg

        # `receive` is a regular async method on ClientWebSocketResponse (no
        # __slots__), so attribute assignment is safe at runtime.  We patch at
        # this level — rather than inside on_message — so that the cursor is
        # tracked for every incoming WS message, including status events
        # ("connected"/"disconnected") that event_filter discards before
        # on_message is invoked.
        ws.receive = _tracking_receive  # type: ignore[assignment] # aiohttp stubs mark receive as non-assignable; runtime monkey-patch is intentional
        return ws

    return connect


_BRIDGE_HEALTH_TIMEOUT = aiohttp.ClientTimeout(total=10)


def _build_health_check(
    health_url: str,
) -> Callable[[aiohttp.ClientSession], Awaitable[str | None]]:
    """Build a probe of ibkr_bridge's link to IB Gateway.

    The relay's WebSocket to the bridge stays up when IB Gateway logs out
    (nightly restart, weekly re-authentication waiting on 2FA): the
    bridge announces ``disconnected`` once and then goes quiet. Its
    ``GET /health`` reports the live state instead, including for a
    relay or bridge that started mid-outage and never saw the event.
    """

    async def health_check(session: aiohttp.ClientSession) -> str | None:
        try:
            async with session.get(health_url, timeout=_BRIDGE_HEALTH_TIMEOUT) as resp:
                if resp.status != 200:
                    return f"ibkr_bridge /health returned HTTP {resp.status}"
                body = await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            # Type only: the message names the host, and alerts leave it.
            return f"ibkr_bridge /health unreachable ({type(exc).__name__})"
        connected = body.get("connected") if isinstance(body, dict) else None
        if connected is True:
            return None
        if connected is False:
            return (
                "ibkr_bridge is not connected to IB Gateway — the Gateway may be"
                " restarting or logged out (its weekly re-login can wait on a"
                " 2FA approval)"
            )
        return "ibkr_bridge /health response has no boolean 'connected' field"

    return health_check


def _build_listener_config(relay_id: RelayId, tz: ZoneInfo) -> ListenerConfig | None:
    """Build ListenerConfig if listener is enabled, else return None."""
    if not is_listener_enabled("ibkr"):
        return None

    exec_events_enabled = _is_exec_events_enabled()

    # Persist bridge last_seq across restarts so reconnects resume from where
    # the relay left off, rather than replaying the full bridge event buffer.
    # Falls back gracefully when the meta-DB path is unavailable (e.g. in tests
    # or read-only environments) — persistence is an optimisation, not required
    # for correctness (dedup remains the primary guard).
    _meta_db_path: str | None = None
    try:
        conn = init_meta_db()
        conn.close()
        _meta_db_path = META_DB_PATH
    except (OSError, sqlite3.Error) as exc:
        log.warning("[ibkr] Bridge seq will not be persisted — meta DB unavailable: %s", exc)

    return ListenerConfig(
        connect=_build_connect(
            _get_bridge_ws_url(), _get_bridge_api_token(),
            relay_id=relay_id, meta_db_path=_meta_db_path,
        ),
        on_message=_on_message_factory(exec_events_enabled, tz),
        event_filter=_event_filter,
        debounce_ms=get_debounce_ms("ibkr"),
        max_fill_age_s=get_max_fill_age_s("ibkr"),
        retry_delays_s=get_retry_delays_s("ibkr"),
        health_check=_build_health_check(_get_bridge_health_url()),
    )


# ── Startup lifecycle ────────────────────────────────────────────────


def _on_start(ctx: StartupContext) -> None:
    ctx.add_logging_filter(RedactTokenFilter())


# ── Dedup aliases ────────────────────────────────────────────────────


def _dedup_aliases(exec_id: str) -> list[str]:
    """Map a TWS execId to the form Flex reports for the same execution.

    TWS appends a 5th dot-segment to combo (BAG) leg execIds
    (``0000fb0a.xxxxxxxx.02.01.01``); Flex statements report the same
    execution truncated to its 4-segment prefix (``0000fb0a.xxxxxxxx.02.01``).
    Without the alias, each path treats the other's ID as an unseen fill and
    sends a duplicate webhook — confirmed for every combo order in production.

    Non-combo execIds (4 segments) and Flex fallback IDs (numeric
    ``transactionId``) have no alternate form and map to nothing.
    """
    parts = exec_id.split(".")
    return [".".join(parts[:4])] if len(parts) == 5 else []


# ── Public API ───────────────────────────────────────────────────────

def build_relay(relay_id: RelayId, notifiers: list[BaseNotifier]) -> BrokerRelay:
    """Build a fully configured IBKR relay instance.

    *relay_id* is given by the registry. Everything this relay persists is
    keyed on it (here: the bridge cursor), never on the broker name.
    """
    # Validate IBKR_ACCOUNT_TIMEZONE fail-fast at boot — a malformed value,
    # or a missing one with Flex polling configured, exits immediately
    # rather than silently defaulting or failing per-fill.
    tz = _get_account_timezone()
    log.info("IBKR account timezone: %s", tz.key if tz else "not set")

    poller_configs = _build_poller_configs(tz)
    # Bridge times carry their own UTC offset; the zone only applies to
    # the bridge's legacy naive format, which falls back to UTC when no
    # zone is set (listener-only deployments need not set one).
    listener_config = _build_listener_config(relay_id, tz or ZoneInfo("UTC"))

    if not poller_configs and listener_config is None:
        raise SystemExit(
            "IBKR relay has neither poller nor listener configured. "
            "Set IBKR_FLEX_TOKEN + IBKR_FLEX_QUERY_ID for polling, "
            "or IBKR_LISTENER_ENABLED=true for real-time events."
        )

    if not poller_configs:
        log.info("IBKR: listener-only mode (poller disabled or no Flex credentials)")
    if listener_config is None:
        log.info("IBKR: poller-only mode (listener disabled)")

    return BrokerRelay(
        id=relay_id,
        broker="ibkr",
        name=relay_id,
        notifiers=notifiers,
        poller_configs=poller_configs,
        listener_config=listener_config,
        on_start=_on_start,
        dedup_aliases=_dedup_aliases,
        book_trade_key=_book_trade_key,
    )
