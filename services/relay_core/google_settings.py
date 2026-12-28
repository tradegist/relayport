"""Google sign-in env getters — each var is read in exactly one place."""

from relay_core.env import get_env


def is_google_client_set() -> bool:
    """Whether both the id and the secret of the Google OAuth client are set.

    Read from GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET. One
    without the other counts as not set.
    """
    return bool(get_env("GOOGLE_OAUTH_CLIENT_ID") and get_env("GOOGLE_OAUTH_CLIENT_SECRET"))
