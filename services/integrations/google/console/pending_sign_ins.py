"""The Google sign-ins under way.

A sign-in starts in the console, continues on Google's pages, and comes back
with the ``state`` it left with. The ``state`` proves that the same session
of the same user asked for it: without that, an attacker could have their
own Google account attached to someone else's notifiers. The PKCE verifier
never leaves the relay, so a stolen code is worth nothing.

A ``state`` is ``<attempt id>.<secret>``. The attempt id is public: the
console's windows name a sign-in by it, and the return page reads it from the
``state`` (``services/console_ui/src/googleAccounts/signIn/googleReturn.ts``),
which Google also returns with an error. Only the whole ``state`` proves
anything.

In memory: a restart only means starting the sign-in again. Only ever
touched from the event-loop thread, with no ``await`` in here: of two
requests with the same ``state``, one finds it.
"""

import hashlib
import secrets
from dataclasses import dataclass, field

from relay_core.owner_id import OwnerId
from relay_core.request_text import encode_request_text

SIGN_IN_LIFETIME_S = 10 * 60

# A new one replaces the oldest of the same user.
MAX_PENDING_PER_OWNER = 5


@dataclass(frozen=True, slots=True)
class SignInRequester:
    """Who asks: a user, in one session."""

    owner_id: OwnerId
    # A hash of the session's token.
    session_hash: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PendingSignIn:
    attempt_id: str
    requester: SignInRequester
    # PKCE.
    verifier: str = field(repr=False)
    # The connection to repair. None when the user chooses a spreadsheet.
    reconnected_id: str | None
    # ``time.monotonic()``.
    began_at: float


def hash_session_token(token: str) -> str:
    # A token comes from a cookie: see ``encode_request_text``.
    return hashlib.sha256(encode_request_text(token)).hexdigest()


class PendingSignIns:
    def __init__(self) -> None:
        # By ``state``, oldest first.
        self._pending: dict[str, PendingSignIn] = {}

    def start(
        self, requester: SignInRequester, *, reconnected_id: str | None, now: float,
    ) -> tuple[str, PendingSignIn]:
        """Return the ``state`` of a new sign-in, and what is kept with it."""
        self._drop_expired(now)
        states_of_owner = [
            state for state, pending in self._pending.items()
            if pending.requester.owner_id == requester.owner_id
        ]
        excess_count = len(states_of_owner) - (MAX_PENDING_PER_OWNER - 1)
        for state in states_of_owner[:max(0, excess_count)]:
            del self._pending[state]
        # Neither part holds a dot.
        attempt_id = secrets.token_urlsafe(12)
        state = f"{attempt_id}.{secrets.token_urlsafe(32)}"
        pending = PendingSignIn(
            attempt_id=attempt_id, requester=requester, verifier=secrets.token_urlsafe(48),
            reconnected_id=reconnected_id, began_at=now,
        )
        self._pending[state] = pending
        return state, pending

    def take(
        self, state: str, requester: SignInRequester, *, now: float,
    ) -> PendingSignIn | None:
        """Return the sign-in *state* belongs to, once.

        None when it is unknown, used, expired, or of another session or
        user. One of another requester stays valid for that requester.
        """
        self._drop_expired(now)
        pending = self._pending.get(state)
        if pending is None or pending.requester != requester:
            return None
        del self._pending[state]
        return pending

    def _drop_expired(self, now: float) -> None:
        for state, pending in list(self._pending.items()):
            if pending.began_at <= now - SIGN_IN_LIFETIME_S:
                del self._pending[state]
