"""What an external service that is not a broker adds to the relay process.

The core knows no such service. Each one is a package of
``services/integrations/``, which imports the core. ``main`` builds them and
passes them on as ``Integration`` objects.
"""

from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from aiohttp import web

if TYPE_CHECKING:
    from relay_core.notifier.google_sheet.sheet_access import SheetAccess


@dataclass(frozen=True, slots=True)
class Integration:
    """One external service, ready to be used by this process.

    Exists only with the web console on.
    """

    # For the logs.
    name: str
    # Adds the service's endpoints to the web console API. All of them must be
    # under ``CONSOLE_API_PREFIX``: the session is only checked there.
    register_routes: Callable[[web.Application], None]
    # Each is started once and runs as long as the process.
    background_jobs: Sequence[Callable[[], Coroutine[Any, Any, None]]] = ()
    # What the Google Sheet notifiers write through. ``main`` registers it
    # before the relays load.
    sheet_access: "SheetAccess | None" = None
