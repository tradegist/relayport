"""Google sign-in env getter — each var is read in exactly one place."""

from dataclasses import dataclass, field

from relay_core.env import get_env

CLIENT_ID_VAR = "GOOGLE_OAUTH_CLIENT_ID"
CLIENT_SECRET_VAR = "GOOGLE_OAUTH_CLIENT_SECRET"


@dataclass(frozen=True, slots=True)
class GoogleClient:
    """The OAuth client of this deployment, created by the host in Google Cloud."""

    client_id: str
    client_secret: str = field(repr=False)


def get_google_client() -> GoogleClient | None:
    """Read GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET.

    Returns None when neither is set: Google Sheet notifiers are then not
    offered.

    Raises:
        SystemExit: When only one is set. It names the missing one.
    """
    client_id, client_secret = get_env(CLIENT_ID_VAR), get_env(CLIENT_SECRET_VAR)
    if not client_id and not client_secret:
        return None
    if not client_id or not client_secret:
        present, missing = (
            (CLIENT_ID_VAR, CLIENT_SECRET_VAR) if client_id
            else (CLIENT_SECRET_VAR, CLIENT_ID_VAR)
        )
        raise SystemExit(
            f"{missing} is missing: {present} is set, and Google sign-in needs both. "
            "Set both or neither"
        )
    return GoogleClient(client_id, client_secret)
