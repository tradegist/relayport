"""Relay core — generic poller and listener engine types.

Broker adapters provide callbacks; the engines handle orchestration
(dedup, aggregate, notify, mark, reconnect, debounce).
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from relay_core.deliveries.recorder import PausedNotifier
from relay_core.notifier.base import BaseNotifier as BaseNotifier
from shared import Fill, RelayName

from .health import DEFAULT_OUTAGE_ALERT_MINUTES

# Re-export domain types so consumers can do ``from relay_core import X``.
from .listener_engine import (
    FatalListenerError as FatalListenerError,
)
from .listener_engine import (
    ListenerConfig as ListenerConfig,
)
from .listener_engine import (
    OnMessageResult as OnMessageResult,
)
from .listener_engine import (
    get_debounce_ms as get_debounce_ms,
)
from .listener_engine import (
    get_max_fill_age_s as get_max_fill_age_s,
)
from .listener_engine import (
    get_retry_delays_s as get_retry_delays_s,
)
from .listener_engine import (
    is_listener_enabled as is_listener_enabled,
)
from .owner_id import OwnerId as OwnerId
from .parsing import require_float as require_float
from .parsing import require_str as require_str
from .poller_engine import (
    FetchConfigError as FetchConfigError,
)
from .poller_engine import (
    FetchError as FetchError,
)
from .poller_engine import (
    PollerConfig as PollerConfig,
)
from .poller_engine import (
    get_poll_interval as get_poll_interval,
)
from .poller_engine import (
    is_poller_enabled as is_poller_enabled,
)
from .relay_id import RelayId as RelayId
from .relay_id import env_relay_id as env_relay_id

# ── Broker relay ─────────────────────────────────────────────────────

@dataclass(slots=True)
class BrokerRelay:
    """A fully configured relay instance for one broker.

    A relay has an id, a broker, notifiers, and optionally a poller and/or
    listener. The registry instantiates one of these per entry in RELAYS.
    """

    # What every key of this relay is built from (dedup rows, watermarks,
    # the bridge cursor, in-flight orders, alert cooldowns, notifier scope).
    # See ``relay_core.relay_id``.
    id: RelayId
    # The adapter it runs, and the ``broker`` field of its webhook payloads.
    broker: RelayName
    # A label for people. A relay defined in env has none of its own: it is
    # its id.
    name: str
    notifiers: list[BaseNotifier]
    # Loaded for fake fills only (FAKE_FILL_RELAYS, development only): it has
    # no adapter, and every fill it gets is made up.
    is_fake_fill_only: bool = False
    # Web console only (all three set by the registry, never by an adapter).
    # Whose relay it is: the admin, for a relay defined in env. Its
    # notifiers and its delivery rows have the same owner. None with the
    # web console off, where nothing is owned.
    owner_id: OwnerId | None = None
    # True makes the engines record every marked delivery in the
    # deliveries db; it stays False when notifiers come from env.
    records_deliveries: bool = False
    # Notifiers that apply to this relay but are turned off: the deliveries db
    # records them as skipped. Replaced together with ``notifiers`` on a
    # live reload — read once per dispatch, never mutate.
    paused_notifiers: list[PausedNotifier] = field(default_factory=list)
    notify_retries: int = 0
    notify_retry_delay_ms: int = 1000
    # Seconds a poller/listener may keep failing before the operator is
    # alerted (0 = never). Set by the registry from OUTAGE_ALERT_MINUTES.
    outage_alert_after_s: int = DEFAULT_OUTAGE_ALERT_MINUTES * 60
    poller_configs: list[PollerConfig] = field(default_factory=list)
    listener_config: ListenerConfig | None = None

    # Lifecycle hook — called by the orchestrator before the event loop starts.
    # Relay adapters use this to register cross-cutting concerns (e.g. log filters).
    on_start: Callable[["StartupContext"], None] | None = None

    # Dedup alias hook — maps an exec ID the broker emits on the listener
    # (WS) path to the alternate IDs its other feed may use for the SAME
    # execution (e.g. IBKR Flex truncates the 5th segment of combo-leg
    # execIds that TWS reports in real time). Pure function; must never
    # return its input. None disables aliasing (Kraken reconciles paths
    # via order-level dedup instead).
    dedup_aliases: Callable[[str], list[str]] | None = None

    # Book-trade classifier for cross-path dedup (see relay_core.dedup).
    # Returns an account-scoped economic key for fills the broker books
    # outside normal execution flow (option assignment/exercise/expiry),
    # which reach both engines with disjoint identifiers; None for every
    # other fill. None here (the default) disables the layer entirely.
    # Keys embed the account id — engines must never log them.
    book_trade_key: Callable[[Fill], str | None] | None = None

    # Runtime state (set by the orchestrator, not by the adapter)
    poll_locks: list[asyncio.Lock] = field(default_factory=list)


# ── Relay startup lifecycle ───────────────────────────────────────────


class StartupContext:
    """Passed to each relay's on_start() during orchestrator startup.

    Relays use this to register cross-cutting concerns without depending
    on the orchestrator directly.  Currently supports logging filters;
    further hooks can be added here as needed.
    """

    def __init__(self) -> None:
        self._log_filters: list[logging.Filter] = []

    def add_logging_filter(self, f: logging.Filter) -> None:
        """Register a filter to be applied to every root logging handler."""
        self._log_filters.append(f)

    def apply(self) -> None:
        """Apply all registered filters to the root logger's handlers.

        Called once by the orchestrator after all relays have started.
        """
        for handler in logging.getLogger().handlers:
            for f in self._log_filters:
                handler.addFilter(f)
