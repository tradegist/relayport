"""Helpers for producing safe-to-log content from sensitive sources."""

from collections.abc import Mapping
from urllib.parse import urlparse

# Only include response body excerpts for content-types that are
# expected to carry structured / human-readable error context.  Larger
# or unstructured types (HTML error pages, binary blobs) are summarised
# by length only so arbitrary receiver output never lands in operator
# logs or alert emails.
_SAFE_BODY_CONTENT_TYPES = frozenset({"application/json", "text/plain"})
_BODY_EXCERPT_MAX_CHARS = 500
_REQUEST_ID_MAX_CHARS = 100
_REQUEST_ID_HEADERS = ("X-Request-Id", "X-Correlation-Id", "Request-Id")


def redact_url(url: str) -> str:
    """Redact likely-sensitive parts of a URL for safe inclusion in logs/alerts.

    URLs commonly embed secrets in three places:

    * the userinfo prefix (``https://user:password@host``) — dropped entirely.
    * the last path segment (Slack/Discord webhook tokens) — masked as ``***``.
    * the query string (``?token=...``) and fragment — dropped entirely.

    Host (with IPv6 bracketing) and any leading path segments are kept so the
    operator can still identify which destination the URL points to.

    Text that is not a URL with a scheme and a host gives ``"<redacted>"``: it
    can be an address written wrongly (``user:password@host/hook/TOKEN``), and
    nothing tells which part of it is a secret. An empty string stays empty.
    """
    if not url:
        return url
    try:
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return "<redacted>"
        # Reconstruct netloc from hostname + port to drop any userinfo
        # (``user:password@``) that would otherwise leak basic-auth creds.
        hostname = parsed.hostname
        if not hostname:
            return "<redacted>"
        safe_host = f"[{hostname}]" if ":" in hostname else hostname
        safe_netloc = safe_host if parsed.port is None else f"{safe_host}:{parsed.port}"

        parts = (parsed.path or "").split("/")
        for i in range(len(parts) - 1, -1, -1):
            if parts[i]:
                parts[i] = "***"
                break
        return f"{parsed.scheme}://{safe_netloc}{'/'.join(parts)}"
    except Exception:
        return "<redacted>"


def safe_http_error_context(
    headers: Mapping[str, str], body: bytes, *, is_body_cut: bool = False,
) -> str:
    """Build a sanitised excerpt of an error response for logs/alerts.

    *body* is what was read of the response, as it came, and *is_body_cut*
    says that the response held more.

    Always safe to include in an exception message:

    * Body is only echoed for ``application/json`` and ``text/plain``
      content-types — HTML, binary, and unknown types are summarised by
      length + content-type only, and so is a body with a
      ``Content-Encoding``: it is not decompressed.
    * Text bodies are capped at 500 chars so a chatty receiver cannot
      flood operator logs.
    * Common request-id headers (``X-Request-Id``, ``X-Correlation-Id``,
      ``Request-Id``) are surfaced when present, capped at 100 chars, so the
      operator can correlate with the receiver's logs even when the body is
      omitted.

    Returns an empty string when the response carries no useful context
    (no body and no request-id headers), so callers can cleanly skip adding
    a trailing separator.
    """
    by_lower_name = {name.lower(): value for name, value in headers.items()}
    parts: list[str] = []

    for header in _REQUEST_ID_HEADERS:
        value = by_lower_name.get(header.lower())
        if value:
            parts.append(f"{header.lower()}={value[:_REQUEST_ID_MAX_CHARS]}")
            break

    content_type = by_lower_name.get("content-type", "").split(";", 1)[0].strip().lower()
    encoding = by_lower_name.get("content-encoding", "").strip().lower()
    is_readable = content_type in _SAFE_BODY_CONTENT_TYPES and encoding in ("", "identity")
    if is_readable and body:
        # Four bytes at most for a character.
        text = body[: _BODY_EXCERPT_MAX_CHARS * 4].decode("utf-8", errors="replace")
        parts.append(f"body: {text[:_BODY_EXCERPT_MAX_CHARS]}")
    elif body:
        kind = content_type or "unknown"
        size = f"more than {len(body)}" if is_body_cut else str(len(body))
        parts.append(f"body: <{size} bytes of {kind}, omitted>")

    return " — ".join(parts)
