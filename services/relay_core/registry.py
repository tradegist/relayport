"""Relay registry — load configured relays from the RELAYS env var.

Reads ``RELAYS`` (comma-separated relay names, e.g. ``ibkr``),
validates each against ``RelayName``, dynamically imports the adapter
module, and calls ``build_relay()`` to produce ``BrokerRelay`` instances.
"""

import importlib
import logging
import os
from typing import cast, get_args

from relay_core.console.settings import is_web_console_enabled
from relay_core.dedup.hashed_book_trade_keys import with_hashed_book_trade_key
from relay_core.encryption.loaded_key import get_loaded_key
from relay_core.made_up_fills import are_made_up_fills_accepted
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.env_import import load_records_at_startup
from relay_core.notifier.records import NotifierRecord
from relay_core.notifier.relay_scope import notifiers_for_relay, paused_notifiers_for_relay
from relay_core.owner_id import OwnerId
from relay_core.relay_id import env_relay_id
from shared import RelayName

from . import BrokerRelay
from .env import get_env
from .health import get_outage_alert_after_s
from .notifier import load_notifiers, load_retry_config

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


def get_fake_fill_relay_names(
    relay_names: list[RelayName], *, is_local_stack: bool = False,
) -> list[RelayName]:
    """Parse and validate the FAKE_FILL_RELAYS env var (development only).

    A relay named here is loaded WITHOUT its broker adapter: no poller, no
    listener, no broker credentials needed. Its only source of fills is the
    ``POST /relays/{relay}/fake-fill`` route, so a developer can watch how
    notifiers behave without touching a broker account.

    Raises:
        SystemExit: On an unknown name, a name also listed in RELAYS (the
            real adapter would run next to it), or when this stack does not
            accept made-up fills (``are_made_up_fills_accepted``).
    """
    raw = get_env("FAKE_FILL_RELAYS")
    if not raw:
        return []

    names: list[RelayName] = []
    for part in raw.split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name not in _VALID_RELAY_NAMES:
            raise SystemExit(
                f"Unknown relay {name!r} in FAKE_FILL_RELAYS. "
                f"Valid: {', '.join(sorted(_VALID_RELAY_NAMES))}"
            )
        if name in relay_names:
            raise SystemExit(
                f"Relay {name!r} is in both RELAYS and FAKE_FILL_RELAYS — a relay "
                "is either connected to its broker or fed fake fills, not both. "
                "Remove it from one of them"
            )
        if name not in names:
            names.append(cast(RelayName, name))

    if names and not are_made_up_fills_accepted(is_local_stack=is_local_stack):
        raise SystemExit(
            "FAKE_FILL_RELAYS is set but DEBUG_WEBHOOK_PATH is not, and this is not "
            "the local stack — fake trades would be sent to the real destinations. "
            "Unset FAKE_FILL_RELAYS, or set DEBUG_WEBHOOK_PATH"
        )
    return names


def _load_adapter(
    relay_name: RelayName, notifiers: list[BaseNotifier],
) -> BrokerRelay:
    """Import a relay adapter and call its build_relay().

    Each adapter lives at ``relays.<name>`` and exports a
    ``build_relay(relay_id, notifiers) -> BrokerRelay`` function. A relay
    defined in env has its env name as id (see ``relay_core.relay_id``).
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

    relay: BrokerRelay = build_fn(env_relay_id(relay_name), notifiers)
    return relay


def load_relays(
    env_relays_owner_id: OwnerId | None = None, *, is_local_stack: bool = False,
) -> list[BrokerRelay]:
    """Load all configured relays from RELAYS env var.

    Notifiers come from env vars, or — when ``WEB_CONSOLE_ENABLED`` is on —
    from the console db (seeded from env on first boot).
    Relays named in ``FAKE_FILL_RELAYS`` (development only) are loaded after
    them, without their broker adapter.

    *env_relays_owner_id* is the owner of every relay defined in env: the
    admin. It must be given with the web console on, and only then. Each
    relay then gets that owner and the notifiers of that owner's store.

    *is_local_stack* allows ``FAKE_FILL_RELAYS`` without the debug inbox.

    Returns:
        List of fully configured BrokerRelay instances, ready to start.

    Raises:
        SystemExit: On invalid RELAYS value or adapter import failure.
        RuntimeError: When an owner is given with the web console off, or
            none with it on.
    """
    if is_web_console_enabled() != (env_relays_owner_id is not None):
        raise RuntimeError(
            "load_relays() needs the owner of the env relays when "
            "WEB_CONSOLE_ENABLED is on, and none when it is off"
        )
    names = get_relay_names()
    fake_fill_names = get_fake_fill_relay_names(names, is_local_stack=is_local_stack)
    relays: list[BrokerRelay] = []

    console_records: list[NotifierRecord] | None = None
    if env_relays_owner_id is not None:
        console_records = load_records_at_startup(
            [*names, *fake_fill_names], env_relays_owner_id,
        )

    for name in [*names, *fake_fill_names]:
        log.info("Loading relay: %s", name)
        prefix = f"{name.upper()}_"
        notifiers: list[BaseNotifier]
        if console_records is None:
            notifiers = load_notifiers(prefix=prefix)
        else:
            notifiers = notifiers_for_relay(
                console_records,
                relay_id=env_relay_id(name), relay_owner_id=env_relays_owner_id,
            )
            log.info(
                "Relay %s: %d notifier(s) from the console db",
                name, len(notifiers),
            )
        retries, retry_delay_ms = load_retry_config(prefix=prefix)
        if name in fake_fill_names:
            # No adapter: nothing is fetched from or connected to the broker.
            relay = BrokerRelay(
                id=env_relay_id(name), broker=name, name=name, notifiers=notifiers,
                is_fake_fill_only=True,
            )
            log.warning(
                "Relay %s is loaded for fake fills only (FAKE_FILL_RELAYS) — "
                "it is not connected to its broker",
                name,
            )
        else:
            relay = _load_adapter(name, notifiers)
        if console_records is not None:
            # Store-defined notifiers have a stable id, which is what the
            # deliveries db keys its rows on.
            relay.records_deliveries = True
            relay.paused_notifiers = paused_notifiers_for_relay(
                console_records,
                relay_id=env_relay_id(name), relay_owner_id=env_relays_owner_id,
            )
            if relay.book_trade_key is not None:
                relay.book_trade_key = with_hashed_book_trade_key(
                    relay.book_trade_key, relay.id, get_loaded_key(),
                )
        # Set here, after the adapter built the relay: an adapter never
        # decides whose relay it is.
        relay.owner_id = env_relays_owner_id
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
