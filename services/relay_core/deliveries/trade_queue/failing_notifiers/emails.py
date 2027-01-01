"""The emails about a notifier that keeps failing: before it is paused, and after.

Names, ids, times and counts only, like every email of the trade queue.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

_NOT_IN_THIS_EMAIL = "The trades and the errors are not in this email.\n"


def _format_time(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M UTC")


@dataclass(frozen=True, slots=True)
class NotifierToWarnAbout:
    notifier_id: str
    name: str
    failing_since: int
    pauses_at: int


@dataclass(frozen=True, slots=True)
class PausedNotifierToTell:
    notifier_id: str
    name: str
    # None when it is not known any more.
    failing_since: int | None
    paused_at: int
    after_days: int
    waiting_trade_count: int


def pause_warning_email(notifiers: Sequence[NotifierToWarnAbout]) -> tuple[str, str]:
    """Subject and body of the email a day before *notifiers* are paused."""
    who = notifiers[0].name if len(notifiers) == 1 else f"{len(notifiers)} notifiers"
    lines = "".join(
        f"{notifier.name} ({notifier.notifier_id}): failing since "
        f"{_format_time(notifier.failing_since)}, paused after {_format_time(notifier.pauses_at)}\n"
        for notifier in notifiers
    )
    return (
        f"[relayport] {who} will be paused if no trade can be written",
        "These notifiers have not written a trade since they began to fail:\n"
        "\n"
        f"{lines}"
        "\n"
        "RelayPort pauses a notifier that fails for this long. Trades that arrive "
        "while it is paused are not written, now or later.\n"
        "\n"
        "To keep it running, open the notifier in the web console, which shows the "
        "problem, and fix it. One written trade is enough. A test row does not count.\n"
        "\n"
        f"{_NOT_IN_THIS_EMAIL}",
    )


def _describe_paused(notifier: PausedNotifierToTell) -> str:
    since = "" if notifier.failing_since is None else (
        f"failing since {_format_time(notifier.failing_since)}, "
    )
    count = notifier.waiting_trade_count
    waiting = "no trade waits" if count == 0 else (
        "1 trade still waits" if count == 1 else f"{count} trades still wait"
    )
    return (
        f"{notifier.name} ({notifier.notifier_id}): {since}"
        f"paused on {_format_time(notifier.paused_at)}, {waiting}\n"
    )


def paused_email(
    notifiers: Sequence[PausedNotifierToTell], *, relay_ids_without_notifier: Sequence[str],
) -> tuple[str, str]:
    """Subject and body of the email about *notifiers* that RelayPort paused.

    *relay_ids_without_notifier*: the relays they left without an enabled one.
    """
    who = f"{notifiers[0].name} was" if len(notifiers) == 1 else f"{len(notifiers)} notifiers were"
    days = {notifier.after_days for notifier in notifiers}
    # One number for all of them, or none.
    for_days = f" for {days.pop()} days" if len(days) == 1 else ""
    without_notifier = "" if not relay_ids_without_notifier else (
        "These relays now have no enabled notifier, so their trades are sent nowhere: "
        f"{', '.join(relay_ids_without_notifier)}\n"
        "\n"
    )
    return (
        f"[relayport] {who} paused: no trade could be written{for_days}",
        "RelayPort paused these notifiers:\n"
        "\n"
        f"{''.join(_describe_paused(notifier) for notifier in notifiers)}"
        "\n"
        "New trades are not written to them, now or later. Trades that still wait are "
        "kept until their time is up. Trades of a notifier that keeps none are not sent "
        "again.\n"
        "\n"
        f"{without_notifier}"
        "To start again, fix the problem shown in the web console and turn the notifier "
        "on. The trades that still wait are then written.\n"
        "\n"
        f"{_NOT_IN_THIS_EMAIL}",
    )
