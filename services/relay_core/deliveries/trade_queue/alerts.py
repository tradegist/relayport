"""The emails of the trade queue: to the owner of a notifier, and to the host.

``send_alert`` knows one address, the host's. Until users have an address of
their own (registration), an email for an owner is sent only when that owner
is the admin, who reads the host's mailbox. For any other owner it is logged
and not sent.

No email holds a trade value, a symbol, the user's code or the text of an
error: ids, names, counts and times only.
"""

import logging
import sqlite3

from relay_core.alerter import AlertResult, send_alert
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.users import get_admin, owner_id_of_user
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.versioned_db import SchemaVersionError

from .limits import LATE_AFTER_S, MAX_UNANSWERED_SENDS, MAX_WAITING_TRADES
from .store import EmailKind, LossSummary, OwnedTradeQueue

log = logging.getLogger("deliveries.trade_queue")


def _is_admin(owner_id: OwnerId) -> bool:
    with connect_console_db() as conn:
        admin = get_admin(conn)
    return admin is not None and owner_id_of_user(admin.id) == owner_id


def alert_owner(owner_id: OwnerId, *, subject: str, body: str, key: str) -> AlertResult:
    """Email the owner of a notifier, if that owner has an address. Never raises."""
    try:
        is_admin = _is_admin(owner_id)
    except (sqlite3.Error, OSError, SchemaVersionError) as exc:
        # The type only: the message can hold a file path.
        log.error("Cannot tell who owner %s is (%s) — email not sent", owner_id, type(exc).__name__)
        return "failed"
    if not is_admin:
        log.warning(
            "An email for owner %s was not sent: only the admin has an address (%s)",
            owner_id, key,
        )
        return "not_configured"
    return send_alert(subject=subject, body=body, key=key)


def alert_host(*, subject: str, body: str, key: str) -> AlertResult:
    """Email the host of the deployment. Never raises."""
    return send_alert(subject=subject, body=body, key=key)


def send_owner_email_if_due(
    queue: OwnedTradeQueue,
    owner_id: OwnerId,
    *,
    notifier_id: str,
    kind: EmailKind,
    interval_s: int,
    subject: str,
    body: str,
    now: int,
) -> AlertResult | None:
    """Email *owner_id* unless an email of this kind went out within *interval_s*.

    The time is recorded in the deliveries db, so a restart sends none
    twice. Returns None when none was due. An email that could not be sent
    is not recorded, and is tried again by the next call.
    """
    if not queue.is_email_due(notifier_id, kind, interval_s=interval_s, now=now):
        return None
    result = alert_owner(
        owner_id, subject=subject, body=body, key=f"trade-queue:{kind}:{owner_id}:{notifier_id}",
    )
    if result in ("sent", "not_configured"):
        queue.record_email(notifier_id, kind, now=now)
    return result


def first_failure_email(
    notifier_name: str, notifier_id: str, *, holds_all: bool, pause_after_days: int,
) -> tuple[str, str]:
    """Subject and body of the email about a notifier's first failure."""
    held = (
        "None of its trades is written until the next try succeeds.\n"
        if holds_all else
        "Its other trades are still written.\n"
    )
    return (
        f"[relayport] {notifier_name}: a trade could not be written",
        f"Notifier:    {notifier_name}\n"
        f"Notifier id: {notifier_id}\n"
        "\n"
        "RelayPort could not write a trade to this notifier. The trade is kept and "
        "tried again: after 1, 5 and 15 minutes, 1 hour, then every 6 hours, for as "
        "long as the notifier keeps unsent trades. "
        f"{held}"
        "Saving the notifier in the web console tries at once.\n"
        "\n"
        f"If no trade can be written for {pause_after_days} days, RelayPort pauses the "
        "notifier.\n"
        "\n"
        "The trade and the error are not in this email: the web console shows them.\n",
    )


def lost_trades_email(
    notifier_name: str, notifier_id: str, summary: LossSummary,
) -> tuple[str, str]:
    """Subject and body of the email about trades that were not delivered."""
    return (
        f"[relayport] {notifier_name}: {summary.lost_trade_count} trade(s) not delivered",
        f"Notifier:       {notifier_name}\n"
        f"Notifier id:    {notifier_id}\n"
        f"Trades lost:    {summary.lost_trade_count}\n"
        f"In deliveries:  {summary.delivery_count}\n"
        "\n"
        "These trades were not written to this notifier, and RelayPort no longer "
        "tries. Either the time the notifier keeps unsent trades was up, or "
        f"{MAX_UNANSWERED_SENDS} sends in a row got no answer (the destination may "
        "then hold them), or what was stored could not be read. They are marked as "
        "processed, so they will not be sent again.\n"
        "\n"
        "At most one email of this kind is sent per notifier and day; it covers "
        "everything lost since the previous one.\n"
        "\n"
        "The trades are not in this email (they may contain account data).\n",
    )


def nearly_full_email(waiting_trade_count: int) -> tuple[str, str]:
    """Subject and body of the email about an owner's queue that is nearly full."""
    return (
        f"[relayport] {waiting_trade_count} trades are waiting to be written",
        f"Trades waiting: {waiting_trade_count}\n"
        f"Limit:          {MAX_WAITING_TRADES}\n"
        "\n"
        "Trades that could not be written yet are kept and tried again. Above the "
        "limit, a new trade is no longer kept: it is sent once, directly, and is "
        "not written if that fails while another notifier received it.\n"
        "\n"
        "Check the notifiers that are failing in the web console.\n",
    )


def tell_host_trades_were_not_queued(relay_id: RelayId, error_type: str) -> None:
    """Email the host that the trade queue could not be written."""
    alert_host(
        subject=f"[relayport] ({relay_id}) trades could not be queued",
        body=(
            f"Relay:   {relay_id}\n"
            f"Failure: {error_type}\n"
            "\n"
            "A trade could not be committed to the trade queue in the deliveries db. "
            "Its fills were not marked as processed, so the relay sends them again, "
            "and the notifiers that did receive them get them again each time.\n"
            "\n"
            "Check the relay-config volume (disk full, permissions) and the relay "
            "logs:\n"
            "  make logs S=relays\n"
        ),
        key=f"trade-queue:not-queued:{relay_id}",
    )


def tell_host_of_server_failure(notifier_id: str, reason: str) -> None:
    """Email the host that a part failed for a reason only the host can fix."""
    alert_host(
        subject=f"[relayport] trade queue: writes fail because of a problem on the server ({reason})",
        body=(
            f"Notifier id: {notifier_id}\n"
            f"Failure:     {reason}\n"
            "\n"
            "A waiting trade could not be written, and the cause is not the "
            "notifier's owner: the user code sandbox does not answer, or a service "
            "this RelayPort is set up for refused. The trade is kept and tried "
            "again every minute.\n"
            "\n"
            "  make logs S=user_code_sandbox\n"
            "  make logs S=relays\n"
        ),
        key="trade-queue:server-failure",
    )


def tell_host_queue_is_late(*, late_owner_count: int, longest_wait_s: int) -> None:
    """Email the host that due trades have waited too long for their turn."""
    alert_host(
        subject=(
            f"[relayport] trade queue is late: a due trade has waited "
            f"{longest_wait_s // 60} minutes"
        ),
        body=(
            f"Owners with late trades: {late_owner_count}\n"
            f"Longest wait:            {longest_wait_s // 60} minutes\n"
            f"Alert threshold:         {LATE_AFTER_S // 60} minutes\n"
            "\n"
            "A trade that is due has not had its turn for that long. Trades that "
            "wait for their next try after a failure of their own notifier are not "
            "counted. Either the worker is stuck, the user code sandbox does not "
            "answer, or there are more slow users than the deployment can serve.\n"
            "\n"
            "  make logs S=relays\n"
            "  make logs S=user_code_sandbox\n"
        ),
        key="trade-queue:late",
    )
