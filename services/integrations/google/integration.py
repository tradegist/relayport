"""What Google adds to the relay process: its endpoints and the weekly refresh."""

import functools

from relay_core.integration import Integration

from .connections import GoogleConnections
from .console.routes import register_google_routes
from .console.settings import get_google_sign_in_settings
from .weekly_refresh import run_weekly_refresh


def build_google_integration() -> Integration:
    """Read the settings and build what the process runs.

    The endpoints and the weekly refresh share one ``GoogleConnections``,
    because its locks and access tokens are in memory. Without a Google
    client nothing is refreshed, and the endpoints can still list and
    disconnect accounts connected earlier.

    Raises:
        SystemExit: When the Google settings are incomplete or invalid.
    """
    settings = get_google_sign_in_settings()
    connections = GoogleConnections(None if settings is None else settings.client)
    return Integration(
        name="google",
        register_routes=functools.partial(
            register_google_routes, connections=connections, settings=settings,
        ),
        background_jobs=(
            () if settings is None else (functools.partial(run_weekly_refresh, connections),)
        ),
    )
