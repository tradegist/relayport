"""Per-application console state, shared by the features' handlers."""

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiohttp import web

from relay_core.relay_id import RelayId

from .auth.sign_in_limits import LoginThrottle, PasswordCheckQueue

if TYPE_CHECKING:
    from relay_core import BrokerRelay


@dataclass(slots=True)
class ConsoleState:
    """Per-application console state."""

    # The live relays — the same objects the engines read notifiers from.
    # Keyed by relay id.
    relays: dict[RelayId, "BrokerRelay"]
    # Serialises "write the store, then swap relay.notifiers". Without it,
    # two overlapping changes could apply their snapshots in the opposite
    # order to their writes and leave the relays on a stale notifier set.
    mutation_lock: asyncio.Lock
    throttle: LoginThrottle
    password_checks: PasswordCheckQueue


CONSOLE_STATE_KEY: web.AppKey[ConsoleState] = web.AppKey("console")
