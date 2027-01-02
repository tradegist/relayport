"""What is stored for a webhook notifier — its settings and its secrets.

!! UI CONTRACT — ``WebhookSettings`` and ``WebhookSecrets`` are also part of
!! the console API (``relay_core.console.models`` builds its request and
!! response models from them), so they are exported to TypeScript by
!! ``make types``. Run it after changing either.

They are defined here, with the notifier they configure, because the
console db stores them and the engines read them back: validation that
holds for the API must hold for a stored row too.
"""

import re
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

SigningSecret = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
_MAX_URL_LENGTH = 2048
_MAX_HEADER_VALUE_LENGTH = 4096
# RFC 9110 field-name: one or more "token" characters.
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


class WebhookSettings(BaseModel):
    """Non-secret webhook settings. Returned by the API as stored."""

    model_config = ConfigDict(extra="forbid")

    url: str
    # Optional custom header sent with every request; its value is a secret.
    headerName: str | None = None

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        url = value.strip()
        if len(url) > _MAX_URL_LENGTH:
            raise ValueError(f"URL is longer than {_MAX_URL_LENGTH} characters")
        if _CONTROL_CHARS_RE.search(url) or " " in url:
            raise ValueError("URL must not contain spaces or control characters")
        try:
            parts = urlsplit(url)
        except ValueError:
            # Not its text: it can quote the user and the password, and this one
            # is logged when the address comes from env (``env_import``).
            raise ValueError("URL host is not a valid host name or IP address") from None
        if parts.scheme not in ("http", "https"):
            raise ValueError("URL must start with http:// or https://")
        if not parts.hostname:
            raise ValueError("URL has no host")
        try:
            valid_port = parts.port != 0  # None (no port given) is fine
        except ValueError:  # not plain ASCII digits, or above 65535
            valid_port = False
        if not valid_port:
            raise ValueError("URL port must be a number from 1 to 65535")
        # The sender reads the address with httpx (``to_request_url``). A URL
        # httpx cannot build a request for (a host name that is not valid IDNA,
        # e.g. one holding a pasted zero-width space, or a dotted address that
        # is not IPv4) would fail every delivery with an error that is not a
        # ``ReceiverError``.
        # httpx only IDNA-encodes non-ASCII hosts, so also run the step the
        # socket layer runs at connect time: it encodes the host with the
        # stdlib "idna" codec, which rejects an empty label ("a..b") or one
        # over 63 characters with a bare UnicodeError.
        try:
            request = httpx.Request("POST", url)
            request.url.raw_host.decode("ascii").encode("idna")
        except (httpx.InvalidURL, UnicodeError):
            raise ValueError("URL host is not a valid host name or IP address") from None
        return url

    @field_validator("headerName")
    @classmethod
    def _check_header_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        name = value.strip()
        if not name:
            return None
        if not _HEADER_NAME_RE.fullmatch(name):
            raise ValueError("Not a valid HTTP header name")
        return name


def check_header_value(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > _MAX_HEADER_VALUE_LENGTH:
        raise ValueError(
            f"Header value is longer than {_MAX_HEADER_VALUE_LENGTH} characters"
        )
    if _CONTROL_CHARS_RE.search(stripped):
        raise ValueError("Header value must not contain control characters")
    # Receivers do not agree on how to read a byte outside ASCII in a header.
    if not stripped.isascii():
        raise ValueError("Header value must contain only ASCII characters")
    return stripped


class WebhookSecrets(BaseModel):
    """Webhook secrets as submitted on create. Never returned by the API."""

    model_config = ConfigDict(extra="forbid")

    # HMAC-SHA256 signing key for the X-Signature-256 header.
    secret: SigningSecret
    headerValue: str | None = None

    _normalise_header_value = field_validator("headerValue")(check_header_value)


def without_orphan_header_value(
    settings: WebhookSettings, secrets: WebhookSecrets,
) -> WebhookSecrets:
    """Drop the header value when there is no header to send it with."""
    if settings.headerName is None and secrets.headerValue is not None:
        return WebhookSecrets(secret=secrets.secret, headerValue=None)
    return secrets
