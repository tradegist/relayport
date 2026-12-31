"""What Google adds to the relay process: its endpoints, the weekly refresh, writing to sheets."""

import functools

from relay_core.integration import Integration

from .connections import GoogleConnections
from .console.routes import register_google_routes
from .console.settings import get_google_sign_in_settings
from .request_limit_alerts import TotalReachedEmails
from .request_limits import RequestLimits
from .sheet_access import GoogleSheetAccess
from .weekly_refresh import run_weekly_refresh


def build_google_integration() -> Integration:
    """Read the settings and build what the process runs.

    The endpoints, the weekly refresh and the notifiers share one
    ``GoogleConnections``, because its locks, access tokens and counts of
    requests are in memory. Without a Google client nothing is refreshed, the endpoints can still
    list and disconnect accounts connected earlier, and a notifier that is
    stored says that Google is not set up.

    Raises:
        SystemExit: When the Google settings are incomplete or invalid.
    """
    settings = get_google_sign_in_settings()
    connections = GoogleConnections(
        None if settings is None else settings.client,
        limits=RequestLimits(on_total_reached=TotalReachedEmails().tell_host),
    )
    return Integration(
        name="google",
        register_routes=functools.partial(
            register_google_routes, connections=connections, settings=settings,
        ),
        background_jobs=(
            () if settings is None else (functools.partial(run_weekly_refresh, connections),)
        ),
        sheet_access=GoogleSheetAccess(connections),
    )
