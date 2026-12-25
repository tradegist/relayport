"""Web console API contract.

!! UI CONTRACT — every type listed for this module in
!! ``schema_gen.py:SCHEMA_MODELS`` is exported to TypeScript (make types)
!! and imported by the web console frontend.

Secrets are write-only: request models accept them, response models only
ever carry a ``SecretStatus``. No response model may hold a secret value.
"""

import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.config import JsonDict

from shared import RelayName

from .auth.settings import MAX_PASSWORD_LENGTH

# Grows as notifier backends are added. Each backend's models pin their own
# single-value ``Literal`` so the per-type models can form a discriminated
# union on ``type``.
NotifierType = Literal["webhook"]

_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
_Secret = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]

# Longest email address (RFC 5321), which is what users other than the admin
# will sign in with.
MAX_SIGN_IN_NAME_LENGTH = 254
_MAX_URL_LENGTH = 2048
_MAX_HEADER_VALUE_LENGTH = 4096
# RFC 9110 field-name: one or more "token" characters.
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _validate_relays(relays: list[RelayName] | None) -> list[RelayName] | None:
    """``None`` means every relay; a list must name at least one, once each."""
    if relays is None:
        return None
    if not relays:
        raise ValueError("Select at least one relay, or apply to all relays")
    if len(set(relays)) != len(relays):
        raise ValueError("A relay is listed more than once")
    return relays


def _non_null_json_schema(schema: JsonDict) -> None:
    """Export a patch field that may be omitted but never be null.

    Such a field is typed ``X | None = None`` only so that ``None`` marks
    "omitted"; a model validator rejects an explicit null. Pydantic exports
    it as ``anyOf: [X, {"type": "null"}]`` with ``"default": null``, which
    would let the generated TypeScript send null. Keep only ``X``.

    ``SkipJsonSchema[None]`` is not used: it turns the field into a
    two-member union at validation time, whose errors name internal schema
    members (``settings.WebhookSettings.url``) and add "Input should be None".
    """
    variants = schema.get("anyOf")
    kept = [v for v in variants if v != {"type": "null"}] if isinstance(variants, list) else []
    only = kept[0] if len(kept) == 1 else None
    if not isinstance(variants, list) or len(variants) != 2 or not isinstance(only, dict):
        # Runs only while a JSON Schema is generated (make types), never on a request.
        raise RuntimeError(f"Expected an 'X | None' JSON schema for a patch field, got {schema}")
    del schema["anyOf"]
    schema.pop("default", None)
    schema.update(only)


# ── Shared pieces ────────────────────────────────────────────────────


class SecretStatus(BaseModel):
    """What the API reveals about a stored secret — never its value."""

    model_config = ConfigDict(extra="forbid")

    isSet: bool
    # Last characters of the stored value, only for secrets long enough
    # that revealing them does not help guess the rest. None otherwise.
    hint: str | None


# ── Webhook notifier ─────────────────────────────────────────────────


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
        parts = urlsplit(url)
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
        # Webhooks are sent with httpx. A URL it cannot build a request for
        # (a host name that is not valid IDNA, e.g. one holding a pasted
        # zero-width space, or a dotted address that is not IPv4) would fail
        # every delivery with an error that is not an httpx.HTTPError.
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


def _check_header_value(value: str | None) -> str | None:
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
    # httpx encodes header values as ASCII; anything else fails every send.
    if not stripped.isascii():
        raise ValueError("Header value must contain only ASCII characters")
    return stripped


class WebhookSecrets(BaseModel):
    """Webhook secrets as submitted on create. Never returned by the API."""

    model_config = ConfigDict(extra="forbid")

    # HMAC-SHA256 signing key for the X-Signature-256 header.
    secret: _Secret
    headerValue: str | None = None

    _normalise_header_value = field_validator("headerValue")(_check_header_value)


class WebhookSecretsPatch(BaseModel):
    """Secret changes on update.

    For each field: omitted = keep the stored value, a string = replace it,
    explicit ``null`` = clear it. ``secret`` is required, so it cannot be
    cleared.
    """

    model_config = ConfigDict(extra="forbid")

    # Null is rejected below, so the exported type must not offer it.
    secret: _Secret | None = Field(default=None, json_schema_extra=_non_null_json_schema)
    headerValue: str | None = None

    _normalise_header_value = field_validator("headerValue")(_check_header_value)

    @model_validator(mode="after")
    def _secret_cannot_be_cleared(self) -> "WebhookSecretsPatch":
        if "secret" in self.model_fields_set and self.secret is None:
            raise ValueError("The signing secret is required and cannot be cleared")
        return self


class WebhookSecretsView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    secret: SecretStatus
    headerValue: SecretStatus


class WebhookNotifierCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["webhook"]
    name: _Name
    enabled: bool
    # None = every relay, including relays added later.
    relays: list[RelayName] | None
    settings: WebhookSettings
    secrets: WebhookSecrets

    _check_relays = field_validator("relays")(_validate_relays)


class WebhookNotifierPatch(BaseModel):
    """Partial update. Omitted fields keep their stored value.

    ``relays`` distinguishes omitted (keep) from explicit ``null`` (every
    relay). ``settings`` replaces the whole settings object when present.
    """

    model_config = ConfigDict(extra="forbid")

    # Only relays accepts null. The other fields reject it (see
    # _no_null_for_required), so their exported types must not offer it.
    name: _Name | None = Field(default=None, json_schema_extra=_non_null_json_schema)
    enabled: bool | None = Field(default=None, json_schema_extra=_non_null_json_schema)
    relays: list[RelayName] | None = None
    settings: WebhookSettings | None = Field(
        default=None, json_schema_extra=_non_null_json_schema,
    )
    secrets: WebhookSecretsPatch | None = Field(
        default=None, json_schema_extra=_non_null_json_schema,
    )

    _check_relays = field_validator("relays")(_validate_relays)

    @model_validator(mode="after")
    def _no_null_for_required(self) -> "WebhookNotifierPatch":
        for field in ("name", "enabled", "settings", "secrets"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null — omit it to keep the stored value")
        return self


class WebhookNotifierView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    type: Literal["webhook"]
    name: str
    enabled: bool
    relays: list[RelayName] | None
    settings: WebhookSettings
    secrets: WebhookSecretsView
    createdAt: str
    updatedAt: str


# Discriminated-union aliases — grow as notifier backends are added.
NotifierCreate = WebhookNotifierCreate
NotifierPatch = WebhookNotifierPatch
NotifierView = WebhookNotifierView


# ── Notifier endpoints ───────────────────────────────────────────────


class NotifierDeliverySummary(BaseModel):
    """What the deliveries db holds for one notifier.

    Counts cover the deliveries db's retention period (``DELIVERY_RETENTION_DAYS``)
    unless stated otherwise.
    """

    model_config = ConfigDict(extra="forbid")

    # Outcome of the most recently updated delivery. Deliveries skipped
    # because the notifier was paused are left out; null when there is no
    # other kind.
    lastState: Literal["delivered", "retrying", "failed"] | None
    # When that delivery was last updated, ISO-8601 UTC. Null with lastState.
    lastAt: str | None
    # Deliveries waiting for their next retry right now.
    retryingCount: int
    # Deliveries the relay gave up on in the last 24 hours: the trades are
    # marked processed and this notifier never accepted them. A failure the
    # relay is still going to send again is not counted.
    notDeliveredLast24hCount: int


class NotifierListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notifiers: list[NotifierView]
    # Notifier id → its delivery summary. A notifier with no recorded
    # delivery has no entry. Null when the deliveries db could not be
    # read: the console must then show the delivery status as unknown, not
    # as "no deliveries".
    deliverySummaries: dict[str, NotifierDeliverySummary] | None
    # True while DEBUG_WEBHOOK_PATH routes every webhook to the debug
    # inbox — the configured destinations shown are not where trades go.
    debugOverrideActive: bool


class NotifierTestResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    # Human-readable outcome. Never contains the destination URL or a secret.
    detail: str
    durationMs: int


# ── Session endpoints ────────────────────────────────────────────────


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # What the user signs in with: the admin's CONSOLE_USER. Compared
    # without regard to case.
    signInName: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=MAX_SIGN_IN_NAME_LENGTH,
        ),
    ]
    # Never trimmed. The length is capped because every submitted password
    # is hashed.
    password: Annotated[
        str, StringConstraints(min_length=1, max_length=MAX_PASSWORD_LENGTH),
    ]


class SessionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authenticated: bool
    # ISO-8601 UTC.
    expiresAt: str


# ── Relay endpoints ──────────────────────────────────────────────────


class RelaySummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: RelayName


class RelayListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    relays: list[RelaySummary]


# ── Errors ───────────────────────────────────────────────────────────


class ConsoleErrorResponse(BaseModel):
    """Body of every non-2xx console API response."""

    model_config = ConfigDict(extra="forbid")

    error: str
    # Validation errors only: dotted field path → message (e.g.
    # ``settings.url``). Absent for every other error.
    fields: dict[str, str] | None = None
