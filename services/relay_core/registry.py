"""Relay registry — load configured relays from the RELAYS env var.

Reads ``RELAYS`` (comma-separated relay names, e.g. ``ibkr``),
validates each against ``RelayName``, dynamically imports the adapter
module, and calls ``build_relay()`` to produce ``BrokerRelay`` instances.
"""

import importlib
import logging
import os
from typing import cast, get_args

from relay_core.console.notifiers import (
    NotifierRecord,
    load_records_at_startup,
    notifiers_for_relay,
    paused_notifiers_for_relay,
)
from relay_core.console.settings import is_web_console_enabled
from relay_core.health import get_outage_alert_after_s
from relay_core.notifier import load_notifiers, load_retry_config
from relay_core.notifier.base import BaseNotifier
from shared import RelayName

from . import BrokerRelay

log = logging.getLogger("relay_registry")

# Build the valid set from the Literal type at runtime.
_VALID_RELAY_NAMES: set[str] = set(get_args(RelayName))


def get_relay_names() -> list[RelayName]:
    """Parse and validate the RELAYS env var.

    Returns:
        List of validated relay names (empty if RELAYS is unset/blank).

    Raises:
        SystemExit: If RELAYS contains an unknown relay name.
    """
    raw = os.environ.get("RELAYS", "").strip()
    if not raw:
        return []

    names: list[RelayName] = []
    for name in raw.split(","):
        name = name.strip().lower()
        if not name:
            continue
        if name not in _VALID_RELAY_NAMES:
            raise SystemExit(
                f"Unknown relay {name!r} in RELAYS. "
                f"Valid: {', '.join(sorted(_VALID_RELAY_NAMES))}"
            )
        names.append(cast(RelayName, name))

    return names


def _load_adapter(
    relay_name: RelayName, notifiers: list[BaseNotifier],
) -> BrokerRelay:
    """Import a relay adapter and call its build_relay().

    Each adapter lives at ``relays.<name>`` and exports a
    ``build_relay(notifiers) -> BrokerRelay`` function.
    """
    module_path = f"relays.{relay_name}"
    try:
        mod = importlib.import_module(module_path)
    except ImportError as exc:
        raise SystemExit(
            f"Failed to import relay adapter {module_path!r}: {exc}"
        ) from exc

    build_fn = getattr(mod, "build_relay", None)
    if build_fn is None:
        raise SystemExit(
            f"Relay adapter {module_path!r} does not export build_relay()"
        )

    relay: BrokerRelay = build_fn(notifiers)
    return relay


def load_relays() -> list[BrokerRelay]:
    """Load all configured relays from RELAYS env var.

    Notifiers come from env vars, or — when ``WEB_CONSOLE_ENABLED`` is on —
    from the web console's config store (seeded from env on first boot).

    Returns:
        List of fully configured BrokerRelay instances, ready to start.

    Raises:
        SystemExit: On invalid RELAYS value or adapter import failure.
    """
    names = get_relay_names()
    relays: list[BrokerRelay] = []

    console_records: list[NotifierRecord] | None = None
    if is_web_console_enabled():
        console_records = load_records_at_startup(names)

    for name in names:
        log.info("Loading relay: %s", name)
        prefix = f"{name.upper()}_"
        notifiers: list[BaseNotifier]
        if console_records is None:
            notifiers = load_notifiers(prefix=prefix)
        else:
            notifiers = notifiers_for_relay(console_records, name)
            log.info(
                "Relay %s: %d notifier(s) from the web console store",
                name, len(notifiers),
            )
        retries, retry_delay_ms = load_retry_config(prefix=prefix)
        relay = _load_adapter(name, notifiers)
        if console_records is not None:
            # Store-defined notifiers have a stable id, which is what the
            # deliveries db keys its rows on.
            relay.records_deliveries = True
            relay.paused_notifiers = paused_notifiers_for_relay(console_records, name)
        relay.notify_retries = retries
        relay.notify_retry_delay_ms = retry_delay_ms
        relay.outage_alert_after_s = get_outage_alert_after_s(name)
        relays.append(relay)
        log.info(
            "Relay %s: %d poller(s), listener=%s",
            name,
            len(relay.poller_configs),
            "enabled" if relay.listener_config else "disabled",
        )

    return relays
