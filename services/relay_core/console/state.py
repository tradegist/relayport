"""Per-application console state, shared by the features' handlers."""

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiohttp import web

from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

from .attempt_limit import AttemptLimit
from .auth.sign_in_limits import PasswordCheckQueue
from .call_queue import CallQueue

if TYPE_CHECKING:
    from relay_core import BrokerRelay


@dataclass(slots=True)
class ConsoleState:
    """Per-application console state."""

    # The live relays of every owner — the same objects the engines read
    # notifiers from. Keyed by relay id. A handler reads them through
    # ``relays_of``.
    relays: dict[RelayId, "BrokerRelay"]
    # Serialises "write the store, then swap relay.notifiers". Without it,
    # two overlapping changes could apply their snapshots in the opposite
    # order to their writes and leave the relays on a stale notifier set.
    mutation_lock: asyncio.Lock
    # Failed logins, by client: a success forgets them.
    login_limit: AttemptLimit
    # Every login, by client, the successful ones included.
    sign_in_limit: AttemptLimit
    password_checks: PasswordCheckQueue
    # Changes of a relay's settings, by owner.
    relay_change_limit: AttemptLimit
    # Previews of a user's code. Which one is next: ``sandbox_code.preview_turns``.
    previews: CallQueue
    # Whether a user's code parses, asked by a save.
    code_checks: CallQueue
    # Every call to Google on request.
    google_calls: CallQueue
    # Test deliveries of webhooks.
    webhook_tests: CallQueue
    # Checks of a file at Google, by owner.
    google_file_check_limit: AttemptLimit
    # Saves, test rows and requested tries of Google Sheet notifiers, by owner.
    google_sheet_change_limit: AttemptLimit
    # Requested tries of the trades that wait for a notifier, by owner and notifier.
    requested_try_limit: AttemptLimit

    def relays_of(self, owner_id: OwnerId) -> dict[RelayId, "BrokerRelay"]:
        """Return the running relays of one owner, keyed by relay id."""
        return {
            relay_id: relay
            for relay_id, relay in self.relays.items()
            if relay.owner_id == owner_id
        }


CONSOLE_STATE_KEY: web.AppKey[ConsoleState] = web.AppKey("console")
