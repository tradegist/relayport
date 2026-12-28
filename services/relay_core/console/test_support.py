"""Shared base for tests that call the console API through a real application.

Named ``test_*`` so that it stays out of the Docker image like every other
test file. It holds no tests.
"""

import asyncio
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar, cast
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from relay_core import BrokerRelay, PollerConfig
from relay_core.console.api import CONSOLE_API_PREFIX
from relay_core.console.auth.middleware import CSRF_HEADER, SESSION_COOKIE
from relay_core.console.auth.passwords import hash_password
from relay_core.console.auth.users import new_user_id, sync_admin_from_env
from relay_core.console_db.connection import connect
from relay_core.console_db.test_support import insert_user
from relay_core.console_db.users import owner_id_of_user
from relay_core.integration import Integration
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.routes import create_app
from shared import RelayName

PASSWORD = "correct-horse-battery"

ADMIN_SIGN_IN_NAME = "admin"

SIGNING_SECRET = "0123456789abcdef-signing-key"

WEBHOOK_URL = "https://example.com/hook"

CSRF_HEADERS = {CSRF_HEADER: "1"}

# A second user, for the tests of what one user can reach of another's.
USER_NAME = "user@example.com"
USER_PASSWORD = "another-long-password"

NOTIFIERS_PATH = f"{CONSOLE_API_PREFIX}/notifiers"

SESSION_PATH = f"{CONSOLE_API_PREFIX}/session"


def make_relay(
    relay_id: str = "ibkr",
    *,
    broker: RelayName | None = None,
    name: str | None = None,
    owner_id: OwnerId | None = None,
) -> BrokerRelay:
    """Build a relay. Like a relay defined in env unless told otherwise: its
    id is also its broker and its name. ``ConsoleTestCase`` gives a relay
    built without an owner to the admin."""
    config = PollerConfig(fetch=lambda: "<xml/>", parse=lambda _raw: ([], []), interval=600)
    relay = BrokerRelay(
        id=RelayId(relay_id),
        broker=broker if broker is not None else cast(RelayName, relay_id),
        name=name if name is not None else relay_id,
        notifiers=[], owner_id=owner_id, poller_configs=[config])
    relay.poll_locks = [asyncio.Lock()]
    return relay


_TestMethod = TypeVar("_TestMethod", bound=Callable[..., Any])

# An endpoint: its method and its path, with the parameters in braces.
Route = tuple[str, str]


class RoutesTriedWithTwoUsers:
    """The routes that a test module tries with two users."""

    def __init__(self) -> None:
        self.routes: set[Route] = set()

    def covers(self, method: str, path: str) -> Callable[[_TestMethod], _TestMethod]:
        """Declare that a test tries the route *method* *path* with two users."""
        def register(test_method: _TestMethod) -> _TestMethod:
            self.routes.add((method, path))
            return test_method
        return register


def find_routes(app: web.Application) -> set[Route]:
    """Return every endpoint *app* serves."""
    return {
        (route.method, route.resource.canonical)
        for route in app.router.routes()
        # aiohttp adds a HEAD route to every GET route.
        if route.resource is not None and route.method != "HEAD"
    }


def login_body(password: str = PASSWORD, sign_in_name: str = ADMIN_SIGN_IN_NAME) -> dict[str, str]:
    return {"signInName": sign_in_name, "password": password}


def create_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": "webhook",
        "name": "Prod hook",
        "enabled": True,
        "relays": None,
        "settings": {"url": WEBHOOK_URL},
        "secrets": {"secret": SIGNING_SECRET},
    }
    body.update(overrides)
    return body


class ConsoleTestCase(AioHTTPTestCase):
    """Console enabled, a throwaway console db, and the admin's two relays."""

    relay_names: tuple[str, ...] = ("ibkr", "kraken")
    extra_env: dict[str, str] = {}  # noqa: RUF012 — read-only class-level test config

    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = str(Path(tmp.name) / "console.sqlite")
        self.deliveries_db_path = str(Path(tmp.name) / "deliveries.sqlite")
        env = {
            "WEB_CONSOLE_ENABLED": "true",
            "CONSOLE_PASSWORD": PASSWORD,
            "CONSOLE_DB_PATH": self.db_path,
            "DELIVERIES_DB_PATH": self.deliveries_db_path,
            "API_TOKEN": "test-token",
            **self.extra_env,
        }
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        if "DEBUG_WEBHOOK_PATH" not in env:
            os.environ.pop("DEBUG_WEBHOOK_PATH", None)
        # What amain() does before the API serves: sign-in reads the users
        # table, never env.
        self.admin_owner_id = owner_id_of_user(sync_admin_from_env(now=int(time.time())))
        self.relays = self.make_relays()
        for relay in self.relays.values():
            if relay.owner_id is None:
                relay.owner_id = self.admin_owner_id
        await super().asyncSetUp()

    def make_relays(self) -> dict[str, BrokerRelay]:
        """The relays the application runs, keyed by id. Override to run others.

        A relay returned without an owner is the admin's.
        """
        return {name: make_relay(name) for name in self.relay_names}

    def add_user(self, sign_in_name: str, password: str) -> OwnerId:
        """Store a second user, who can then sign in, and return their owner id.

        Written straight to the users table: nothing in the console creates
        a user but the admin yet.
        """
        user_id = new_user_id()
        with connect(self.db_path) as conn:
            insert_user(
                conn, user_id, sign_in_name=sign_in_name, password_hash=hash_password(password),
            )
        return owner_id_of_user(user_id)

    async def get_application(self) -> web.Application:
        return create_app(list(self.relays.values()), self.make_integrations())

    def make_integrations(self) -> list[Integration]:
        """The external services the application uses. Override to add some.

        Called with ``extra_env`` in place.
        """
        return []

    async def _login(
        self, password: str = PASSWORD, sign_in_name: str = ADMIN_SIGN_IN_NAME,
    ) -> dict[str, str]:
        """Log in and return the headers an authenticated request needs.

        The cookie is ``Secure``, so the test client's jar will not send it
        over plain HTTP — it is attached explicitly instead.
        """
        resp = await self.client.post(
            SESSION_PATH, json=login_body(password, sign_in_name), headers=CSRF_HEADERS,
        )
        self.assertEqual(resp.status, 200, await resp.text())
        token = resp.cookies[SESSION_COOKIE].value
        return {"Cookie": f"{SESSION_COOKIE}={token}", **CSRF_HEADERS}

    async def _create(self, auth: dict[str, str], **overrides: Any) -> dict[str, Any]:
        resp = await self.client.post(NOTIFIERS_PATH, json=create_body(**overrides), headers=auth)
        self.assertEqual(resp.status, 201, await resp.text())
        created: dict[str, Any] = await resp.json()
        return created

    def _stored_count(self) -> int:
        """How many notifiers the console db holds, whoever owns them."""
        with connect(self.db_path) as conn:
            count: int = conn.execute("SELECT COUNT(*) FROM notifiers").fetchone()[0]
        return count
