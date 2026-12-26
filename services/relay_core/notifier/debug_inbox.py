"""The debug inbox — where every notifier sends while ``DEBUG_WEBHOOK_PATH`` is set."""

import os

_DEBUG_SERVICE_NAME = "debug"
_DEBUG_SERVICE_PORT = 9000


def get_debug_webhook_path() -> str:
    return os.environ.get("DEBUG_WEBHOOK_PATH", "").strip()


def debug_webhook_url() -> str:
    """Return the debug inbox URL, or ``""`` when no override is active.

    When ``DEBUG_WEBHOOK_PATH`` is set, every webhook is routed to the debug
    service (container-to-container) instead of its configured target.
    """
    debug_path = get_debug_webhook_path()
    if not debug_path:
        return ""
    return (
        f"http://{_DEBUG_SERVICE_NAME}:{_DEBUG_SERVICE_PORT}/debug/webhook/"
        f"{debug_path}"
    )
