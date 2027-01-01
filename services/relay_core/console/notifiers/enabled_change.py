"""Turning a notifier on or off with a patch, whatever its type."""

from dataclasses import dataclass

from relay_core.console_db.notifiers import RelayPortPause
from relay_core.notifier.base_record import BaseNotifierRecord


@dataclass(frozen=True, slots=True)
class EnabledState:
    """Whether a notifier is on, since when, and who turned it off."""

    enabled: bool
    turned_on_at: str | None
    relayport_pause: RelayPortPause | None


def change_enabled(
    record: BaseNotifierRecord, enabled: bool | None, *, now: str,
) -> EnabledState:
    """Return the state of *record* once a patch sets it to *enabled*. None keeps it.

    A notifier that RelayPort paused stays so, with its reason, until its
    owner turns it on: saving its form does not hide why it is off.
    """
    if enabled is None or enabled == record.enabled:
        return EnabledState(record.enabled, record.turned_on_at, record.relayport_pause)
    return EnabledState(
        enabled=enabled,
        turned_on_at=now if enabled else record.turned_on_at,
        relayport_pause=None,
    )
