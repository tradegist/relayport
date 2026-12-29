"""Notifier registry — load, validate, and dispatch to configured backends."""

import logging
import time
import uuid
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel

from relay_core.alerter import send_alert
from relay_core.deliveries.latest_trade_recorder import (
    LatestTradeKind,
    hand_over_latest_trades,
)
from relay_core.deliveries.recorder import (
    DeliveryRecorder,
    PausedNotifier,
    open_delivery_recorder,
)
from relay_core.deliveries.trade_queue.alerts import tell_host_trades_were_not_queued
from relay_core.deliveries.trade_queue.queueing import (
    OWNER_DIRECT_SENDS,
    DirectSendTurnNotTakenError,
    DispatchedTrades,
    NotifierToQueue,
    TradeQueueDispatch,
    TradesNotQueuedError,
    open_trade_queue_dispatch,
)
from relay_core.deliveries.trade_queue.wake import wake_trade_queue
from relay_core.env import get_env, get_env_int
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

from .audit import log_payload
from .base import BaseNotifier, EnvBuildableNotifier, NotifierSendError, describe_notifier
from .debug_inbox import debug_webhook_url
from .models import WebhookPayloadTrades
from .queued_notifier import (
    DIRECT_SEND_LIMIT_S,
    QueuedNotifier,
    QueuedSendError,
    QueuedTrade,
    SendKind,
)
from .webhook.notifier import WebhookNotifier

log = logging.getLogger("notifier")


class NotificationError(Exception):
    """Raised when ALL notifier backends fail to deliver."""

    def __init__(self, failures: list[tuple[str, Exception]]) -> None:
        self.failures = failures
        names = ", ".join(name for name, _ in failures)
        super().__init__(f"All notifiers failed: {names}")

# The backends ``NOTIFIERS`` can name in env files.
REGISTRY: dict[str, type[EnvBuildableNotifier]] = {
    "webhook": WebhookNotifier,
}


def _get_notifiers_config(prefix: str, suffix: str) -> tuple[str, str]:
    """Read ``{prefix}NOTIFIERS{suffix}``, falling back to ``NOTIFIERS{suffix}``.

    Returns ``(resolved_var_name, value)`` so errors can name the var that
    supplied the value: the prefixed var when it holds a value, else the
    generic var (whose value may be empty). As in ``get_env``, a blank
    prefixed var counts as unset.
    """
    generic = f"NOTIFIERS{suffix}"
    if prefix:
        prefixed = f"{prefix}{generic}"
        value = get_env(prefixed)
        if value:
            return prefixed, value
    return generic, get_env(generic)


def configured_notifier_names(prefix: str = "", suffix: str = "") -> list[str]:
    """Parse ``{prefix}NOTIFIERS{suffix}`` into validated backend names.

    Returns an empty list when no backend is configured (dry-run).

    Raises:
        SystemExit: If a name is not in ``REGISTRY``. The message names the
            var the value came from: ``{prefix}NOTIFIERS{suffix}`` when it
            holds a value, else the generic ``NOTIFIERS{suffix}``.
    """
    label, raw = _get_notifiers_config(prefix, suffix)
    names = [n.strip() for n in raw.split(",") if n.strip()]
    for name in names:
        if name not in REGISTRY:
            msg = (
                f"Unknown notifier {name!r} in {label}. "
                f"Available: {', '.join(REGISTRY)}"
            )
            # Not logged as well: callers print or log the message, and Python prints
            # it if nothing catches the exit. Logging it too printed it twice in the CLI.
            raise SystemExit(msg)
    return names


def load_notifiers(prefix: str = "", suffix: str = "") -> list[BaseNotifier]:
    """Read NOTIFIERS env var, instantiate backends, return ready list.

    Each backend validates its own configuration in ``__init__``.

    Args:
        prefix: Relay-specific prefix (e.g. ``"IBKR_"``).  Each var is
                tried as ``{prefix}{var}{suffix}`` first, falling back
                to ``{var}{suffix}`` when the prefixed version is unset.
        suffix: Env var suffix for multi-instance support (e.g. "_2").

    Returns:
        List of ready-to-use notifier instances. Empty list = dry-run mode.

    Raises:
        SystemExit: If a notifier name is unknown or a backend rejects its config.
    """
    names = configured_notifier_names(prefix, suffix)
    if not names:
        label = f"{prefix}NOTIFIERS{suffix}" if prefix else f"NOTIFIERS{suffix}"
        log.info("No notifiers configured (%s is empty) — dry-run mode", label)
        _warn_orphaned_notifier_vars(prefix, suffix)
        return []

    notifiers: list[BaseNotifier] = []
    for name in names:
        notifiers.append(REGISTRY[name].from_env(prefix=prefix, suffix=suffix))
        log.info("Loaded notifier: %s (prefix=%s, suffix=%s)", name, prefix or "-", suffix or "-")

    return notifiers


def _warn_orphaned_notifier_vars(prefix: str = "", suffix: str = "") -> None:
    """Warn if any registered notifier's env vars are set but NOTIFIERS is empty."""
    label = f"{prefix}NOTIFIERS{suffix}" if prefix else f"NOTIFIERS{suffix}"
    for name, cls in REGISTRY.items():
        orphaned: list[str] = []
        for var in cls.required_env_vars():
            if get_env(var, prefix, suffix):
                orphaned.append(f"{prefix}{var}{suffix}" if prefix else f"{var}{suffix}")
        if orphaned:
            log.warning(
                "%s is empty but %s env vars are set: %s. "
                "Add %s=%s to enable delivery, "
                "or remove them to silence this warning.",
                label, name, ", ".join(orphaned), label, name,
            )


def validate_notifier_env(prefix: str = "", suffix: str = "") -> bool:
    """Check whether NOTIFIERS env vars are valid by instantiating backends.

    Returns True if NOTIFIERS is set and all backends accept their config.
    Returns False if NOTIFIERS is empty (no notifiers configured).
    Calls die() if a backend rejects its config (missing env vars).

    Designed for CLI pre-deploy validation (cli/_pre_sync_hook).
    """
    _, raw = _get_notifiers_config(prefix, suffix)
    if not raw:
        # Warn if notifier env vars are set but NOTIFIERS is empty —
        # likely a misconfiguration after the notifier migration.
        _warn_orphaned_notifier_vars(prefix, suffix)
        return False

    names = [n.strip() for n in raw.split(",") if n.strip()]

    for name in names:
        cls = REGISTRY.get(name)
        if cls is None:
            return False  # unknown notifier — let runtime error handle it

        try:
            cls.from_env(prefix=prefix, suffix=suffix)
        except SystemExit as exc:
            from cli.core import die  # lazy: cli/ not available in Docker containers
            detail = str(exc) if str(exc) else f"Notifier {name!r} partially configured"
            die(f"{detail} — check env vars")

    return True


def load_retry_config(prefix: str = "", suffix: str = "") -> tuple[int, int]:
    """Read NOTIFY_RETRIES and NOTIFY_RETRY_DELAY_MS from env.

    Supports relay-specific prefix (e.g. ``IBKR_NOTIFY_RETRIES``) with
    fallback to the generic var, and multi-instance suffix (e.g. ``_2``).

    Returns:
        (retries, retry_delay_ms) tuple.

    Raises:
        SystemExit: On invalid values or out-of-range.
    """
    name_r, retries = get_env_int("NOTIFY_RETRIES", prefix, suffix, "0")
    if retries < 0 or retries > 5:
        raise SystemExit(f"Invalid {name_r}={retries} — must be 0-5")

    name_d, delay_ms = get_env_int("NOTIFY_RETRY_DELAY_MS", prefix, suffix, "1000")
    if delay_ms < 0 or delay_ms > 30000:
        raise SystemExit(f"Invalid {name_d}={delay_ms} — must be 0-30000")

    return retries, delay_ms


def can_retry_now(exc: Exception) -> bool:
    """Return True if another attempt within the same dispatch can help.

    The failure says so itself. An exception that is not a
    ``NotifierSendError`` is unexpected, and not tried again.
    """
    return isinstance(exc, NotifierSendError) and exc.can_retry_now


def can_retry_later(exc: Exception) -> bool:
    """Return True if sending the payload again later can help (see ``can_retry_now``)."""
    return isinstance(exc, NotifierSendError) and exc.can_retry_later


def is_transient_failure(exc: Exception) -> bool:
    """Return True if a failed dispatch is worth retrying later.

    A ``NotificationError`` is transient when at least one backend failed
    with an error it says is worth retrying later (for a webhook: 5xx,
    timeout, network). When every backend answered 4xx the payload itself
    was rejected, and resending it cannot help — e.g. Pipedream returns 400
    once its daily quota is spent.

    Any other exception (SQLite, FX enrichment, …) happened before a
    receiver judged the payload, so it counts as transient.
    """
    if isinstance(exc, NotificationError):
        return any(can_retry_later(failure) for _, failure in exc.failures)
    return True


def short_failure_reason(exc: Exception) -> str:
    """Return a brief, subject-line-friendly reason from an exception.

    Safe to store and display: the reason the backend gave (an HTTP status,
    an error type) or the exception type, never the exception message (a
    transport error's message embeds the URL).
    """
    if isinstance(exc, NotifierSendError):
        return exc.reason
    return type(exc).__name__


def _describe_failure(notifier: BaseNotifier, exc: Exception) -> str:
    """The failure as logs and alert emails show it.

    The exception's text helps to diagnose, but holds the destination URL.
    That URL is a value the web console stores encrypted, so for a
    console-built notifier only the short reason is given.
    """
    return str(exc) if notifier.owner_id is None else short_failure_reason(exc)


def _format_alert_subject(
    notifier_name: str, exc: Exception, relay_id: RelayId | None,
) -> str:
    relay_part = f" ({relay_id})" if relay_id else ""
    return f"[relayport] {notifier_name}{relay_part} failed: {short_failure_reason(exc)}"


def _format_alert_body(
    notifier: BaseNotifier,
    exc: Exception,
    *,
    relay_id: RelayId | None,
    attempts: int,
) -> str:
    """Build the plain-text email body.

    Explicit field-by-field formatting (never ``str(payload)``) so a future
    change to a notifier cannot accidentally leak the trade payload into the
    alert email.
    """
    # Console-built notifiers carry an operator-given name; env-built ones
    # are told apart by their env suffix.
    if notifier.display_name:
        instance_line = (
            f"Name:        {notifier.display_name}\n"
            f"Id:          {notifier.instance_label}\n"
        )
    else:
        instance_line = f"Suffix:      {notifier.instance_label or '(none)'}\n"
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        f"Notifier:    {type(notifier).__name__}\n"
        f"Relay:       {relay_id or '(unknown)'}\n"
        f"{instance_line}"
        f"Destination: {notifier.destination}\n"
        f"Attempts:    {attempts}\n"
        f"Failure:     {_describe_failure(notifier, exc)}\n"
        f"Time (UTC):  {timestamp}\n"
        "\n"
        "Trade payload is intentionally omitted (may contain account data).\n"
        "\n"
        "To diagnose, view logs on the droplet:\n"
        "  make logs S=relays\n"
        "or\n"
        "  ssh root@$DROPLET_IP "
        "\"cd /opt/relayport && docker compose logs --tail=200 relays\"\n"
    )


def _send_with_retries(
    notifier: BaseNotifier,
    payload: BaseModel,
    *,
    retries: int,
    retry_delay_ms: int,
) -> tuple[Exception | None, int]:
    """Send to one notifier, retrying a retryable failure up to *retries* times.

    Returns ``(error, attempts_made)``; the error is None on success.
    """
    last_exc: Exception | None = None
    attempts_made = 0
    for attempt in range(1 + retries):
        attempts_made = attempt + 1
        try:
            notifier.send(payload)
            return None, attempts_made
        except Exception as exc:
            last_exc = exc
            if attempt < retries and can_retry_now(exc):
                delay_s = retry_delay_ms / 1000.0
                log.warning(
                    "Notifier %s attempt %d/%d failed: %s — retrying in %.1fs",
                    describe_notifier(notifier), attempts_made, 1 + retries,
                    _describe_failure(notifier, exc), delay_s,
                )
                time.sleep(delay_s)
            else:
                # Non-retryable (e.g. 4xx) or last attempt — stop retrying
                break
    return last_exc, attempts_made


def _alert_failure(
    notifier: BaseNotifier,
    exc: Exception,
    *,
    relay_id: RelayId | None,
    attempts: int,
) -> None:
    """Email the operator about a failed notifier. Never raises."""
    notifier_name = type(notifier).__name__
    instance = notifier.instance_label or "-"
    try:
        send_alert(
            subject=_format_alert_subject(notifier_name, exc, relay_id),
            body=_format_alert_body(
                notifier, exc,
                relay_id=relay_id,
                attempts=attempts,
            ),
            key=f"{notifier_name}:{relay_id or '-'}:{instance}",
        )
    except Exception:
        log.exception(
            "send_alert raised — suppressing to preserve notify contract",
        )


def _recorded_name(notifier: BaseNotifier) -> str:
    """The name a notifier is recorded under in the deliveries db."""
    return notifier.display_name or type(notifier).__name__


class NotifierOwnerMismatchError(Exception):
    """A relay was about to send to a notifier that belongs to another owner.

    Sending a user's trades to another user's destination is the worst leak
    this system can have, so the dispatch is refused as a whole. The message
    names ids only.
    """


def _refuse_notifiers_of_another_owner(
    notifiers: list[BaseNotifier],
    *,
    relay_id: RelayId | None,
    owner_id: OwnerId | None,
) -> None:
    """Raise unless every notifier has the relay's owner.

    The last check before a payload leaves. ``relay_scope.applies_to_relay``
    already keeps another owner's notifier off a relay's list; this catches
    a list that was built or assigned wrongly.
    """
    foreign_ids = [
        notifier.instance_label for notifier in notifiers if notifier.owner_id != owner_id
    ]
    if foreign_ids:
        raise NotifierOwnerMismatchError(
            f"Relay {relay_id or '(unknown)'} was given {len(foreign_ids)} notifier(s) "
            f"of another owner ({', '.join(foreign_ids)}) — nothing was sent"
        )


def notify(
    notifiers: list[BaseNotifier],
    payload: BaseModel,
    *,
    retries: int = 0,
    retry_delay_ms: int = 1000,
    relay_id: RelayId | None = None,
    owner_id: OwnerId | None = None,
    record_deliveries: bool = False,
    paused_notifiers: Sequence[PausedNotifier] = (),
    latest_trade_kind: LatestTradeKind | None = "real",
    send_kind: SendKind = "regular",
) -> None:
    """Dispatch payload to all configured notifiers.

    *owner_id* is the owner of the relay that dispatches (None with the web
    console off). Every notifier must have that same owner: if one does
    not, nothing is sent to any of them.

    Each backend is retried up to ``retries`` times when its failure says
    that trying again at once can help (for a webhook: 5xx, timeout,
    network error, and not 4xx).
    If at least one backend succeeds, return normally (log warnings for failures).
    If ALL backends fail, raise ``NotificationError`` — caller must NOT mark fills.

    A failed backend (after retries exhausted) also triggers an operational
    email alert via :mod:`relay_core.alerter` — best-effort, throttled, and
    fully optional (silent no-op when alert env vars are unset).

    ``record_deliveries`` (web console only) writes one deliveries db row
    per notifier. It also has the latest trade of each source kept for the
    relay's owner, whatever becomes of the delivery: as *latest_trade_kind*,
    or not at all when that is None. And it changes two things:

    * A notifier whose failure can be retried later while another succeeds
      is queued in the deliveries db, and the delivery retry worker sends
      it the payload
      again. Returning normally then means "delivered, or durably queued",
      so the caller still marks the fills.
    * A notifier the deliveries db already holds this delivery for (delivered, or
      queued for retry) is not sent it again.

    Pass it only where the fills are marked afterwards. Sends that are
    repeated on purpose or that share a ``deliveryId`` with a later real
    delivery (replay, preliminary fills, test deliveries) must not record.
    ``paused_notifiers`` get a ``skipped`` row and are never sent.

    A ``QueuedNotifier`` is not sent the payload here. After every other
    notifier was sent it, its trades are committed to the trade queue, which
    counts as a success even when it is the only notifier: returning
    normally then means "delivered, or durably queued", and the queue's
    worker writes the trades. Two exceptions, sent directly instead: a
    notifier that keeps unsent trades for 0 days, and an owner whose queue
    is full. *send_kind* says what the dispatch is: a queued notifier takes
    the trades of a ``replay`` once more, and is not given a ``preliminary``
    send, nor a payload without trades.

    Raises:
        NotifierOwnerMismatchError: A notifier has another owner than the
            relay. Nothing was sent. The caller must NOT mark fills.
        NotificationError: Every backend failed.
        RetryNotQueuedError: ``record_deliveries`` only — a retry could not
            be queued. The caller must NOT mark fills.
        TradesNotQueuedError: The trade queue could not be read or written.
            The other notifiers were sent the payload, and get it again
            when the engine re-sends. The caller must NOT mark fills.
    """
    _refuse_notifiers_of_another_owner(notifiers, relay_id=relay_id, owner_id=owner_id)
    log_payload(relay_id, payload)

    queued_notifiers = [n for n in notifiers if isinstance(n, QueuedNotifier)]
    # What the trade queue is given: None when no queued notifier takes this payload.
    trades_to_queue: DispatchedTrades | None = None
    if queued_notifiers:
        notifiers = [n for n in notifiers if not isinstance(n, QueuedNotifier)]
        if send_kind == "regular" and not record_deliveries:
            raise RuntimeError(
                "notify() was given a queued notifier without record_deliveries: say "
                "that the send is a replay or preliminary, or record it"
            )
        if not isinstance(payload, WebhookPayloadTrades):
            raise RuntimeError(
                f"A queued notifier cannot be given a {type(payload).__name__}"
            )
        if relay_id is None or owner_id is None:
            raise RuntimeError(
                f"Cannot queue delivery {payload.deliveryId}: notify() was called "
                "with a queued notifier but without the relay id or its owner"
            )
        if send_kind == "preliminary" or not payload.data:
            queued_notifiers = []
        else:
            trades_to_queue = DispatchedTrades(
                owner_id=owner_id, relay_id=relay_id, delivery_id=payload.deliveryId,
                broker=payload.broker, trades=payload.data,
                # A replay's rows have an id of their own, so they never meet
                # those of the delivery it repeats.
                replay_id=uuid.uuid4().hex if send_kind == "replay" else "",
            )

    if not record_deliveries:
        if trades_to_queue is None:
            _dispatch(
                notifiers, payload,
                retries=retries, retry_delay_ms=retry_delay_ms, relay_id=relay_id,
                recorder=None, delivered_or_queued_ids=frozenset(),
            )
            return
        with open_trade_queue_dispatch(trades_to_queue) as trade_queue:
            _dispatch(
                notifiers, payload,
                retries=retries, retry_delay_ms=retry_delay_ms, relay_id=relay_id,
                recorder=None, delivered_or_queued_ids=frozenset(),
                queued_notifiers=queued_notifiers, trade_queue=trade_queue,
            )
        return

    if not isinstance(payload, WebhookPayloadTrades):
        raise RuntimeError(
            f"Cannot record the delivery of a {type(payload).__name__}: only "
            "payloads with a deliveryId can be recorded"
        )
    if relay_id is None or owner_id is None:
        raise RuntimeError(
            f"Cannot record delivery {payload.deliveryId}: notify() was called "
            "with record_deliveries but without the relay id or its owner"
        )
    if latest_trade_kind is not None:
        hand_over_latest_trades(
            payload.data, owner_id=owner_id, relay_id=relay_id, kind=latest_trade_kind,
        )
    with open_delivery_recorder(
        owner_id=owner_id, relay_id=relay_id, delivery_id=payload.deliveryId,
    ) as recorder:
        for paused in paused_notifiers:
            if paused.is_queued and not payload.data:
                continue
            recorder.record_skipped(paused)
        # Only a payload with trades has an id derived from broker
        # identifiers. An errors-only payload hashes its error text, and
        # the same text can legitimately be reported twice.
        delivered_or_queued_ids = (
            recorder.find_delivered_or_queued_notifier_ids() if payload.data else set()
        )
        if trades_to_queue is None:
            _dispatch(
                notifiers, payload,
                retries=retries, retry_delay_ms=retry_delay_ms, relay_id=relay_id,
                recorder=recorder, delivered_or_queued_ids=delivered_or_queued_ids,
            )
            return
        with open_trade_queue_dispatch(trades_to_queue) as trade_queue:
            _dispatch(
                notifiers, payload,
                retries=retries, retry_delay_ms=retry_delay_ms, relay_id=relay_id,
                recorder=recorder, delivered_or_queued_ids=delivered_or_queued_ids,
                queued_notifiers=queued_notifiers, trade_queue=trade_queue,
            )


# What a direct send that did not fail leaves behind. ``delivered``: the
# notifier has every trade of the payload, from this send or an earlier one.
# ``already_handled``: nothing was sent, because the delivery has a row that
# says what became of it (its trades wait in the queue or were written, or
# the relay gave up on it). That row must not be written over.
_DirectSendOutcome = Literal["delivered", "already_handled"]


def _send_directly(
    notifier: QueuedNotifier[object],
    payload: WebhookPayloadTrades,
    trade_queue: TradeQueueDispatch,
    *,
    owner_id: OwnerId,
) -> _DirectSendOutcome | Exception:
    """Write the trades of *payload* with *notifier* now. Returns the outcome, or the error.

    One direct send per owner at a time. The trades the notifier was given
    before are left out, which is checked while holding the owner's turn: a
    second dispatch of the same trades waits, then finds them written.

    Raises:
        TradesNotQueuedError: When that check cannot be made. Nothing was
            sent by this notifier.
    """
    try:
        with OWNER_DIRECT_SENDS.take_turn(owner_id, wait_limit_s=DIRECT_SEND_LIMIT_S) as waited_s:
            trades = trade_queue.find_trades_not_handled(notifier.instance_label)
            if trades is None:
                log.info(
                    "Notifier %s: this delivery is already handled (its trades wait in the "
                    "trade queue, or it was delivered or given up) — not sent again",
                    describe_notifier(notifier),
                )
                return "already_handled"
            if not trades:
                log.info(
                    "Notifier %s already has the trades of this delivery — not sent again",
                    describe_notifier(notifier),
                )
                return "delivered"
            notifier.send_directly(
                [
                    QueuedTrade(
                        trade=trade, broker=payload.broker, relay_id=RelayId(payload.relayId),
                    )
                    for trade in trades
                ],
                limit_s=max(DIRECT_SEND_LIMIT_S - waited_s, 0.0),
            )
            trade_queue.remember_trades_sent_directly(notifier.instance_label, trades)
    except DirectSendTurnNotTakenError as exc:
        return QueuedSendError(
            str(exc), reason="Another direct send was going on",
            outcome="not_sent", cause="trade",
        )
    except TradesNotQueuedError:
        raise
    except Exception as exc:
        return exc
    return "delivered"


def _send_or_queue(
    queued_notifiers: Sequence[QueuedNotifier[object]],
    payload: BaseModel,
    trade_queue: TradeQueueDispatch | None,
    *,
    relay_id: RelayId | None,
    recorder: DeliveryRecorder | None,
    delivered_or_queued_ids: AbstractSet[str],
    failed: list[tuple[BaseNotifier, Exception, int]],
) -> int:
    """Handle the queued notifiers of a dispatch. Returns how many count as a success.

    Direct sends first (0 days, or the owner's queue is full), then one
    commit that stores the trades for all the others. A direct send that
    fails is appended to *failed*, also when this function then raises. A
    notifier in *delivered_or_queued_ids* already has this delivery: it is
    not sent directly again, and its row is left as it is.

    Raises:
        TradesNotQueuedError: The queue could not be read or written.
    """
    if trade_queue is None or not isinstance(payload, WebhookPayloadTrades):
        raise RuntimeError("Queued notifiers were dispatched without the trade queue")
    succeeded = 0
    is_full = trade_queue.is_full()
    to_queue: list[QueuedNotifier[object]] = []
    for notifier in queued_notifiers:
        if notifier.keep_unsent_days > 0 and not is_full:
            to_queue.append(notifier)
            continue
        if notifier.owner_id is None:
            raise RuntimeError(f"Queued notifier {notifier.instance_label} has no owner")
        if notifier.instance_label in delivered_or_queued_ids:
            # Before the owner's turn is asked for: a turn that is not taken
            # would be recorded as a failure over the ``delivered`` row.
            log.info(
                "Notifier %s already has this delivery — not sent again",
                describe_notifier(notifier),
            )
            succeeded += 1
            continue
        if is_full and notifier.keep_unsent_days > 0:
            log.warning(
                "The trade queue of notifier %s's owner is full — sent directly, not kept",
                describe_notifier(notifier),
            )
        outcome = _send_directly(notifier, payload, trade_queue, owner_id=notifier.owner_id)
        if isinstance(outcome, Exception):
            log.error(
                "Notifier %s failed a direct send: %s",
                describe_notifier(notifier), _describe_failure(notifier, outcome),
            )
            failed.append((notifier, outcome, 1))
            _alert_failure(notifier, outcome, relay_id=relay_id, attempts=1)
            continue
        succeeded += 1
        # A delivery that is already handled keeps its row: recording
        # ``delivered`` over trades that wait would leave them unwritten.
        if outcome == "delivered" and recorder is not None:
            recorder.record_delivered(
                notifier.instance_label, _recorded_name(notifier), attempts=1,
            )
    if to_queue:
        queued_counts = trade_queue.queue_trades(
            [
                NotifierToQueue(
                    notifier_id=notifier.instance_label,
                    notifier_name=_recorded_name(notifier),
                    keep_unsent_days=notifier.keep_unsent_days,
                )
                for notifier in to_queue
            ],
            has_debug_override=bool(debug_webhook_url()),
        )
        succeeded += len(to_queue)
        for notifier in to_queue:
            log.info(
                "Notifier %s: %d trade(s) queued",
                describe_notifier(notifier), queued_counts.get(notifier.instance_label, 0),
            )
        wake_trade_queue()
    return succeeded


def _dispatch(
    notifiers: list[BaseNotifier],
    payload: BaseModel,
    *,
    retries: int,
    retry_delay_ms: int,
    relay_id: RelayId | None,
    recorder: DeliveryRecorder | None,
    delivered_or_queued_ids: AbstractSet[str],
    queued_notifiers: Sequence[QueuedNotifier[object]] = (),
    trade_queue: TradeQueueDispatch | None = None,
) -> None:
    """Send *payload* to each notifier and settle the outcome (see ``notify``).

    *queued_notifiers* come last, with *trade_queue*: the commit that stores
    their trades is the step closest to the caller's mark.
    """
    if not notifiers and not queued_notifiers:
        log.info("No notifiers configured — skipping notification")
        return

    succeeded = 0
    failed: list[tuple[BaseNotifier, Exception, int]] = []

    for notifier in notifiers:
        if notifier.instance_label in delivered_or_queued_ids:
            # Reached only when an earlier dispatch of this delivery got
            # this far and the fills were then left unmarked (a crash, or
            # a failed mark).
            log.info(
                "Notifier %s already has this delivery (or a retry of it "
                "is queued) — not sent again",
                describe_notifier(notifier),
            )
            succeeded += 1
            continue

        last_exc, attempts_made = _send_with_retries(
            notifier, payload, retries=retries, retry_delay_ms=retry_delay_ms,
        )
        if last_exc is None:
            succeeded += 1
            if recorder is not None:
                # Written at once, not after the loop: if the process dies
                # before the fills are marked, the re-send skips this notifier.
                recorder.record_delivered(
                    notifier.instance_label, _recorded_name(notifier),
                    attempts=attempts_made,
                )
            continue

        log.error(
            "Notifier %s failed after %d attempt(s): %s",
            describe_notifier(notifier), attempts_made,
            _describe_failure(notifier, last_exc),
        )
        failed.append((notifier, last_exc, attempts_made))
        _alert_failure(
            notifier, last_exc, relay_id=relay_id, attempts=attempts_made,
        )

    if queued_notifiers:
        try:
            succeeded += _send_or_queue(
                queued_notifiers, payload, trade_queue,
                relay_id=relay_id, recorder=recorder,
                delivered_or_queued_ids=delivered_or_queued_ids, failed=failed,
            )
        except TradesNotQueuedError as not_queued:
            # Nothing is marked, so the engine sends these fills again.
            if recorder is not None:
                for notifier, failure, attempts_made in failed:
                    recorder.record_failed(
                        notifier.instance_label, _recorded_name(notifier),
                        attempts=attempts_made, error=short_failure_reason(failure),
                        is_resent_by_engine=True,
                    )
            log.error("%s — the fills stay unmarked and are sent again", not_queued)
            if relay_id is not None:
                tell_host_trades_were_not_queued(
                    relay_id, type(not_queued.__cause__ or not_queued).__name__,
                )
            raise

    failures = [(describe_notifier(notifier), exc) for notifier, exc, _ in failed]

    if succeeded == 0:
        if recorder is not None:
            # Nothing is marked, so the engine sends these fills again;
            # no retry is queued as well.
            for notifier, exc, attempts_made in failed:
                recorder.record_failed(
                    notifier.instance_label, _recorded_name(notifier),
                    attempts=attempts_made, error=short_failure_reason(exc),
                    is_resent_by_engine=True,
                )
        raise NotificationError(failures)

    if not failed:
        return

    names = ", ".join(name for name, _ in failures)
    if recorder is None:
        log.warning(
            "%d/%d notifier(s) failed: %s — fills will be marked processed"
            " (partial success)",
            len(failed), len(notifiers), names,
        )
        return

    # Partial success: the fills are about to be marked, so the engine will
    # not send them again. Every retryable failure must be committed to the
    # deliveries db before this returns — queue_retry raises if it cannot be.
    queued = 0
    payload_json = payload.model_dump_json()
    # Recorded on the retry: a payload sent to the debug inbox (possibly a
    # made-up fill) must never reach the notifier's own destination later.
    has_debug_override = bool(debug_webhook_url())
    for notifier, exc, attempts_made in failed:
        notifier_id = notifier.instance_label
        # A direct send that failed is never kept for a retry: its notifier
        # keeps no unsent trade, or its owner's queue is full.
        if isinstance(notifier, QueuedNotifier) or not can_retry_later(exc):
            recorder.record_failed(
                notifier_id, _recorded_name(notifier),
                attempts=attempts_made, error=short_failure_reason(exc),
                is_resent_by_engine=False,
            )
        elif recorder.queue_retry(
            notifier_id, _recorded_name(notifier),
            attempts=attempts_made, error=short_failure_reason(exc),
            payload_json=payload_json, has_debug_override=has_debug_override,
        ):
            queued += 1
    log.warning(
        "%d/%d notifier(s) failed: %s — fills will be marked processed;"
        " %d queued for retry in the deliveries db, %d not retried",
        len(failed), len(notifiers), names, queued, len(failed) - queued,
    )
