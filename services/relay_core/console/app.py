"""Web console API — wiring.

Registers every feature's routes on the application. All of them are under
``CONSOLE_API_PREFIX``, and all but the login need a session, which
``auth.middleware.console_auth_middleware`` checks:

    auth.routes          /session
    notifiers.routes     /notifiers
    relays               /relays
    sandbox_code.routes  /sandbox-code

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
from .auth.sign_in_limits import (
    LOGIN_WINDOW_S,
    MAX_LOGIN_ATTEMPTS,
    MAX_SIGN_INS_PER_CLIENT,
    PasswordCheckQueue,
)
from .google_calls import MAX_FILE_CHECKS_PER_MINUTE, build_google_call_queue
from .notifiers.delivery_tester import build_webhook_test_queue
from .notifiers.google_sheet_checks import (
    MAX_REQUESTED_TRIES_PER_MINUTE,
    MAX_SHEET_CHANGES_PER_MINUTE,
)
from .notifiers.routes import register_notifier_routes
from .relays import MAX_RELAY_CHANGES_PER_MINUTE, register_relay_routes
from .sandbox_code.code_runs import build_code_check_queue, build_preview_queue
from .sandbox_code.routes import register_sandbox_code_routes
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

    previews = build_preview_queue()
    code_checks = build_code_check_queue()
    google_calls = build_google_call_queue()
    webhook_tests = build_webhook_test_queue()
    app[CONSOLE_STATE_KEY] = ConsoleState(
        relays=relays,
        mutation_lock=asyncio.Lock(),
        login_limit=AttemptLimit(MAX_LOGIN_ATTEMPTS, LOGIN_WINDOW_S),
        sign_in_limit=AttemptLimit(MAX_SIGN_INS_PER_CLIENT, LOGIN_WINDOW_S),
        password_checks=PasswordCheckQueue(),
        relay_change_limit=AttemptLimit(MAX_RELAY_CHANGES_PER_MINUTE, 60),
        previews=previews,
        code_checks=code_checks,
        google_calls=google_calls,
        webhook_tests=webhook_tests,
        google_file_check_limit=AttemptLimit(MAX_FILE_CHECKS_PER_MINUTE, 60),
        google_sheet_change_limit=AttemptLimit(MAX_SHEET_CHANGES_PER_MINUTE, 60),
        requested_try_limit=AttemptLimit(MAX_REQUESTED_TRIES_PER_MINUTE, 60),
    )

    async def close_call_queues(_: web.Application) -> None:
        previews.close()
        code_checks.close()
        google_calls.close()
        webhook_tests.close()

    app.on_cleanup.append(close_call_queues)

    register_session_routes(app.router)
    register_notifier_routes(app.router)
    register_relay_routes(app.router)
    register_sandbox_code_routes(app)
    for integration in integrations:
        integration.register_routes(app)

    log.info(
        "Web console API enabled under %s (state-changing requests need the %s header)",
        CONSOLE_API_PREFIX, CSRF_HEADER,
    )
