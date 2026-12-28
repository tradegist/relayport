"""What the console answers when something about Google fails.

The messages are for the user. None repeats what Google said.
"""

import contextlib
import logging
from collections.abc import Iterator

from integrations.google.connections import MAX_CONNECTIONS_PER_OWNER
from integrations.google.errors import (
    ConnectionEndedError,
    ConnectionNotFoundError,
    FileRefusedError,
    GoogleClientRefusedError,
    GoogleNotConfiguredError,
    GoogleUnavailableError,
    GrantRefusedError,
    ScopeNotGrantedError,
    SignInOverlapsDisconnectError,
    WrongAccountError,
)
from relay_core.console.api import ApiError
from relay_core.console.call_queue import CallQueueFullError
from relay_core.console_db.google_connections import (
    OwnerNotFoundError,
    TooManyGoogleConnectionsError,
)

log = logging.getLogger("console.google")

# One message for a ``state`` that is unknown, used, expired or someone
# else's, for a code Google refuses, and for a sign-in that a disconnect
# overlapped: the disconnect can be another user's, which no answer may tell.
SIGN_IN_NOT_VALID = "This Google sign-in is no longer valid. Start it again"

# Sent with a 429 when every place is taken: a call lasts a few seconds.
_QUEUE_RETRY_AFTER_S = 5


@contextlib.contextmanager
def google_errors_as_api_errors() -> Iterator[None]:
    """Turn every expected failure into its ``ApiError``."""
    try:
        yield
    except ConnectionNotFoundError:
        raise ApiError(404, "Google account not found") from None
    except GrantRefusedError as exc:
        log.warning("Google refused the code of a sign-in (%s)", exc)
        raise ApiError(400, SIGN_IN_NOT_VALID) from None
    except ScopeNotGrantedError:
        raise ApiError(
            400,
            "RelayPort was not given access to the file. Sign in again and leave the "
            "permission ticked",
        ) from None
    except WrongAccountError:
        raise ApiError(
            400,
            "This is another Google account than the one to reconnect. Sign in again and "
            "choose the same account",
        ) from None
    except FileRefusedError as exc:
        raise ApiError(400, exc.user_message) from None
    except TooManyGoogleConnectionsError:
        raise ApiError(
            409,
            f"You already have {MAX_CONNECTIONS_PER_OWNER} Google accounts connected. "
            "Disconnect one first",
        ) from None
    except SignInOverlapsDisconnectError:
        raise ApiError(400, SIGN_IN_NOT_VALID) from None
    except ConnectionEndedError:
        raise ApiError(
            409, "RelayPort no longer has access to this Google account. Reconnect it",
        ) from None
    except GoogleNotConfiguredError:
        raise ApiError(409, "Google is not set up on this RelayPort") from None
    except OwnerNotFoundError:
        raise ApiError(401, "Not signed in") from None
    except GoogleClientRefusedError:
        # Logged, and the host told, where it was found.
        raise ApiError(
            502, "Google refuses this RelayPort. Its administrator was told",
        ) from None
    except GoogleUnavailableError as exc:
        log.warning("Google could not be used: %s", exc)
        raise ApiError(502, "Google did not answer as expected. Try again later") from None
    except CallQueueFullError:
        log.warning("Request refused: too many calls to Google in progress")
        raise ApiError(
            429, "Too many requests at the moment. Try again in a few seconds",
            headers={"Retry-After": str(_QUEUE_RETRY_AFTER_S)},
        ) from None
