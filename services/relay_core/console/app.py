"""Web console API — wiring.

Registers every feature's routes on the application. All of them are under
``CONSOLE_API_PREFIX``, and all but the login need a session, which
``auth.middleware.console_auth_middleware`` checks:

    auth.routes       /session
    notifiers.routes  /notifiers
    relays            /relays

A new feature adds its ``routes`` module and one call in ``setup_console``. The
endpoints of an external service come with its ``Integration``.
"""

import asyncio
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from aiohttp import web

from relay_core.integration import Integration
from relay_core.relay_id import RelayId

from .api import CONSOLE_API_PREFIX
from .attempt_limit import AttemptLimit
from .auth.middleware import CSRF_HEADER
from .auth.routes import register_session_routes
from .auth.settings import get_admin_sign_in_name, get_console_password, get_session_ttl_s
from .auth.sign_in_limits import LOGIN_WINDOW_S, MAX_LOGIN_ATTEMPTS, PasswordCheckQueue
from .notifiers.routes import register_notifier_routes
from .relays import register_relay_routes
from .state import CONSOLE_STATE_KEY, ConsoleState

if TYPE_CHECKING:
    from relay_core import BrokerRelay

log = logging.getLogger("console.app")


def setup_console(
    app: web.Application,
    relays: dict[RelayId, "BrokerRelay"],
    integrations: Sequence[Integration] = (),
) -> None:
    """Register the console API on *app*.

    The caller must also install ``console_auth_middleware`` on the
    application, and must already have run ``auth.users.sync_admin_from_env()``:
    sign-in reads the users table, never env. Validates the console's env
    config so a bad value stops the relay at boot instead of failing the
    first request.

    Raises:
        SystemExit: When CONSOLE_USER, CONSOLE_PASSWORD or
            CONSOLE_SESSION_HOURS is invalid.
    """
    get_admin_sign_in_name()
    get_console_password()
    get_session_ttl_s()

    app[CONSOLE_STATE_KEY] = ConsoleState(
        relays=relays,
        mutation_lock=asyncio.Lock(),
        login_limit=AttemptLimit(MAX_LOGIN_ATTEMPTS, LOGIN_WINDOW_S),
        password_checks=PasswordCheckQueue(),
    )

    register_session_routes(app.router)
    register_notifier_routes(app.router)
    register_relay_routes(app.router)
    for integration in integrations:
        integration.register_routes(app)

    log.info(
        "Web console API enabled under %s (state-changing requests need the %s header)",
        CONSOLE_API_PREFIX, CSRF_HEADER,
    )
