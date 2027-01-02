"""Limits on sign-in: how many attempts a client has, and a cap on the
password checks running at once.

Two ``AttemptLimit`` count the attempts of a client: the failed ones, which a
success forgets, and all of them, which nothing forgets. Without the second,
a client that signs in correctly again and again is never stopped, and its
password checks keep everyone else out of the queue. The queue is in memory,
so a relay restart clears it, and it is only ever touched from the
event-loop thread.
"""

import asyncio
from collections import Counter
from collections.abc import Callable
from typing import ParamSpec, TypeVar

from aiohttp import web

_Params = ParamSpec("_Params")

_ResultT = TypeVar("_ResultT")

# Failed sign-ins of a client. A success forgets them.
MAX_LOGIN_ATTEMPTS = 5

LOGIN_WINDOW_S = 15 * 60

# Sign-ins of a client, the successful ones included, in the same time. A
# session lasts hours, so nobody needs more: it keeps one client from running
# password checks without end, each of which also stores a session.
MAX_SIGN_INS_PER_CLIENT = 20

# One password check is an Argon2 run: about 19 MiB and tens of milliseconds
# of CPU, for a request anyone can send. Two at once, and a few waiting.
MAX_CONCURRENT_PASSWORD_CHECKS = 2

MAX_WAITING_PASSWORD_CHECKS = 8

# Running or waiting, for one client: the others keep the rest of the places.
MAX_PASSWORD_CHECKS_PER_CLIENT = 2


def client_key(request: web.Request) -> str:
    """Identify the caller for throttling. Never log the returned value.

    Behind Caddy the peer is always the proxy, so the first
    ``X-Forwarded-For`` hop is used — Caddy overwrites that header with the
    real client address unless ``trusted_proxies`` is configured. The relay
    port is not published in production, so a client cannot reach it
    directly to forge the header.
    """
    forwarded = request.headers.get("X-Forwarded-For", "")
    first_hop = forwarded.split(",", 1)[0].strip()
    return first_hop or request.remote or "unknown"


class PasswordCheckQueueFullError(Exception):
    """Too many password checks are already running or waiting."""


class PasswordCheckQueue:
    """Runs password checks in worker threads, a bounded number at a time.

    Sign-in is open to anyone and each check costs memory and CPU, so a
    burst must queue and then be refused, not fan out over the thread pool
    the engines also use. One client has *max_per_client* of the places, so
    that it cannot take them all. Only ever touched from the event-loop
    thread: ``run`` checks the room left and takes its place with no
    ``await`` in between.
    """

    def __init__(
        self,
        max_concurrent: int = MAX_CONCURRENT_PASSWORD_CHECKS,
        max_waiting: int = MAX_WAITING_PASSWORD_CHECKS,
        max_per_client: int = MAX_PASSWORD_CHECKS_PER_CLIENT,
    ) -> None:
        self._slots = asyncio.Semaphore(max_concurrent)
        self._max_accepted = max_concurrent + max_waiting
        self._max_per_client = max_per_client
        # Checks running or waiting for a slot, by client (``client_key``).
        self._accepted: Counter[str] = Counter()

    async def run(
        self,
        client: str,
        check: Callable[_Params, _ResultT],
        *args: _Params.args,
        **kwargs: _Params.kwargs,
    ) -> _ResultT:
        """Run the blocking *check* of *client* in a worker thread and return its result.

        Raises:
            PasswordCheckQueueFullError: When the queue is full, or *client*
                has as many places as one client may have. Nothing ran.
        """
        is_full = self._accepted.total() >= self._max_accepted
        if is_full or self._accepted[client] >= self._max_per_client:
            raise PasswordCheckQueueFullError
        self._accepted[client] += 1
        try:
            async with self._slots:
                return await asyncio.to_thread(check, *args, **kwargs)
        finally:
            self._accepted[client] -= 1
            if not self._accepted[client]:
                del self._accepted[client]
