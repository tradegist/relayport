"""What signing in with Google needs from env."""

from dataclasses import dataclass

from integrations.google.settings import GoogleClient, get_google_client
from relay_core.console.settings import get_console_public_url

# The page Google sends the browser back to. Registered in Google Cloud with
# the console's address in front.
RETURN_PATH = "/console/google/return"


@dataclass(frozen=True, slots=True)
class GoogleSignInSettings:
    client: GoogleClient
    # The console's origin, without a slash at the end.
    console_url: str

    @property
    def return_address(self) -> str:
        return f"{self.console_url}{RETURN_PATH}"


def get_google_sign_in_settings() -> GoogleSignInSettings | None:
    """Return what Google sign-in needs, or None when no client is set.

    Only called with the web console on: without it nothing uses Google.

    Raises:
        SystemExit: When only a part of the client is set, or when
            CONSOLE_PUBLIC_URL is missing or invalid while a client is set.
    """
    client = get_google_client()
    if client is None:
        return None
    try:
        console_url = get_console_public_url()
    except SystemExit as exc:
        raise SystemExit(f"{exc}. Google sign-in needs it") from None
    return GoogleSignInSettings(client, console_url)
