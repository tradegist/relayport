"""Limits on sign-in: a per-client throttle on attempts, and a cap on the
password checks running at once.

Both are in memory, so a relay restart clears them, and both are only ever
touched from the event-loop thread.
"""

import asyncio
import math
from collections import deque
from collections.abc import Callable
from typing import ParamSpec, TypeVar

from aiohttp import web

_Params = ParamSpec("_Params")

_ResultT = TypeVar("_ResultT")

MAX_LOGIN_ATTEMPTS = 5

LOGIN_WINDOW_S = 15 * 60

# Upper bound on tracked clients, so a flood of distinct addresses cannot
# grow the throttle without limit.
_MAX_TRACKED_CLIENTS = 4096

# One password check is an Argon2 run: about 19 MiB and tens of milliseconds
# of CPU, for a request anyone can send. Two at once, and a few waiting.
MAX_CONCURRENT_PASSWORD_CHECKS = 2

MAX_WAITING_PASSWORD_CHECKS = 8


class LoginThrottle:
    """Per-client sliding-window limit on login attempts.

    In-memory, so a relay restart clears it. Only ever touched from the
    event-loop thread, and ``register_attempt`` checks and records in one
    call with no ``await`` in between — concurrent logins cannot all slip
    past the limit before any of them is counted.
    """

    def __init__(
        self,
        max_attempts: int = MAX_LOGIN_ATTEMPTS,
        window_s: float = LOGIN_WINDOW_S,
    ) -> None:
        self._max_attempts = max_attempts
        self._window_s = window_s
        self._attempts: dict[str, deque[float]] = {}

    def _prune(self, client: str, now: float) -> deque[float]:
        attempts = self._attempts.get(client)
        if attempts is None:
            return deque()
        while attempts and attempts[0] <= now - self._window_s:
            attempts.popleft()
        if not attempts:
            del self._attempts[client]
        return attempts

    def _prune_all(self, now: float) -> None:
        for client in list(self._attempts):
            self._prune(client, now)

    def register_attempt(self, client: str, now: float) -> int:
        """Count one login attempt.

        Returns 0 when the attempt may proceed, otherwise the number of
        seconds the client must wait. A successful login should call
        ``reset()`` so only failures add up.
        """
        attempts = self._prune(client, now)
        if len(attempts) >= self._max_attempts:
            return max(1, math.ceil(attempts[0] + self._window_s - now))
        if not attempts:
            if len(self._attempts) >= _MAX_TRACKED_CLIENTS:
                self._prune_all(now)
            if len(self._attempts) >= _MAX_TRACKED_CLIENTS:
                # Fail closed: refuse clients we cannot track.
                return math.ceil(self._window_s)
            attempts = self._attempts.setdefault(client, deque())
        attempts.append(now)
        return 0

    def reset(self, client: str) -> None:
        self._attempts.pop(client, None)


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
    the engines also use. Only ever touched from the event-loop thread:
    ``run`` checks the room left and takes its place with no ``await`` in
    between.
    """

    def __init__(
        self,
        max_concurrent: int = MAX_CONCURRENT_PASSWORD_CHECKS,
        max_waiting: int = MAX_WAITING_PASSWORD_CHECKS,
    ) -> None:
        self._slots = asyncio.Semaphore(max_concurrent)
        self._max_accepted = max_concurrent + max_waiting
        # Checks running or waiting for a slot.
        self._accepted = 0

    async def run(
        self,
        check: Callable[_Params, _ResultT],
        *args: _Params.args,
        **kwargs: _Params.kwargs,
    ) -> _ResultT:
        """Run the blocking *check* in a worker thread and return its result.

        Raises:
            PasswordCheckQueueFullError: When the queue is full. Nothing ran.
        """
        if self._accepted >= self._max_accepted:
            raise PasswordCheckQueueFullError
        self._accepted += 1
        try:
            async with self._slots:
                return await asyncio.to_thread(check, *args, **kwargs)
        finally:
            self._accepted -= 1
