"""Web console env getters shared by every feature — the on/off flag and the
console's public address.

Each var is read in exactly one place: the admin's login and the session
lifetime in ``auth.settings``, the db path in ``relay_core.console_db.settings``.
"""

import ipaddress
import re
from urllib.parse import urlsplit

from relay_core.env import get_env

PUBLIC_URL_VAR = "CONSOLE_PUBLIC_URL"

LOCAL_HOST = "localhost"

_TRUE = ("1", "true", "yes")
_FALSE = ("0", "false", "no", "")


def is_web_console_enabled() -> bool:
    """Read WEB_CONSOLE_ENABLED (default: off).

    When on, notifiers come from the console db instead of env
    vars, and the console API is served.

    Raises:
        SystemExit: When the value is not a recognised boolean.
    """
    raw = get_env("WEB_CONSOLE_ENABLED").lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise SystemExit(
        f"Invalid WEB_CONSOLE_ENABLED={raw!r} — must be true/false (or 1/0, yes/no)"
    )


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _is_domain_name(host: str) -> bool:
    labels = host.split(".")
    return len(host) <= 253 and len(labels) >= 2 and all(
        re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels
    )


def get_console_public_url() -> str:
    """Read CONSOLE_PUBLIC_URL: the origin people open the console at.

    Such as ``https://trade.example.com``: a scheme, a host and an optional
    port, without a path. Returned in lower case, without a slash at the end.

    Raises:
        SystemExit: When it is missing or is anything else. The value is not
            repeated: a domain does not belong in the logs.
    """
    raw = get_env(PUBLIC_URL_VAR).lower().removesuffix("/")
    if not raw:
        raise SystemExit(
            f"{PUBLIC_URL_VAR} is required — set it to the address the console is opened at, "
            "such as https://trade.example.com"
        )
    try:
        parts = urlsplit(raw)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        raise SystemExit(f"Invalid {PUBLIC_URL_VAR} — it is not an address") from None
    origin = f"{parts.scheme}://{host}" + ("" if port is None else f":{port}")
    if raw != origin or not host:
        raise SystemExit(
            f"Invalid {PUBLIC_URL_VAR} — it must be a scheme, a host and an optional port only, "
            "such as https://trade.example.com"
        )
    if _is_ip_address(host):
        raise SystemExit(f"Invalid {PUBLIC_URL_VAR} — it must be a domain name, not an IP address")
    if host != LOCAL_HOST and not _is_domain_name(host):
        raise SystemExit(f"Invalid {PUBLIC_URL_VAR} — its host is not a domain name")
    if parts.scheme != "https" and not (parts.scheme == "http" and host == LOCAL_HOST):
        raise SystemExit(
            f"Invalid {PUBLIC_URL_VAR} — it must start with https:// "
            f"(http:// is accepted for {LOCAL_HOST} only)"
        )
    return origin
