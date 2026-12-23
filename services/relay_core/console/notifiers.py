"""Typed notifier records — the bridge between the store, the API and the engines.

The store persists opaque JSON; the API speaks Pydantic models; the engines
hold ``BaseNotifier`` instances. This module converts between the three:

    store row  ⇄  NotifierRecord  →  NotifierView      (API response, no secrets)
                                  →  BaseNotifier      (what the engines call)

It also owns the one-time import of env-defined notifiers, the live reload
that swaps ``relay.notifiers``, and the test delivery.

Adding a notifier backend means: a record class here (joined into the
``NotifierRecord`` union), its models in ``models.py``, and a branch for it
in each function below that builds or reads a record.
"""

import logging
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx
from pydantic import TypeAdapter, ValidationError

from relay_core.deliveries.recorder import PausedNotifier
from relay_core.env import get_env
from relay_core.notifier import REGISTRY, configured_notifier_names
from relay_core.notifier.base import BaseNotifier
from relay_core.notifier.models import WebhookPayloadTrades
from relay_core.notifier.webhook import (
    WebhookConfig,
    WebhookNotifier,
    debug_webhook_url,
)
from shared import RelayName, safe_http_error_context

from .models import (
    NotifierCreate,
    NotifierPatch,
    NotifierTestResult,
    NotifierView,
    SecretStatus,
    WebhookNotifierView,
    WebhookSecrets,
    WebhookSecretsView,
    WebhookSettings,
)
from .store import (
    NotifierRow,
    StoreCorruptError,
    connect,
    is_seeded,
    list_notifiers,
    seed_notifiers,
)

if TYPE_CHECKING:
    from relay_core import BrokerRelay

log = logging.getLogger("console.notifiers")

_WEBHOOK_TYPE = "webhook"

# A hint shows the last characters of a stored secret so the operator can
# tell which one is set. Only for secrets long enough that four characters
# do not meaningfully help guess the rest.
_HINT_MIN_SECRET_LENGTH = 16
_HINT_LENGTH = 4

_RELAYS_ADAPTER: TypeAdapter[list[RelayName] | None] = TypeAdapter(list[RelayName] | None)


@dataclass(frozen=True, slots=True)
class WebhookRecord:
    """A stored webhook notifier, fully typed, secrets included."""

    id: str
    name: str
    enabled: bool
    # None = every relay.
    relays: list[RelayName] | None
    settings: WebhookSettings
    secrets: WebhookSecrets
    created_at: str
    updated_at: str


# Union alias — grows as notifier backends are added.
NotifierRecord = WebhookRecord


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_notifier_id() -> str:
    return uuid.uuid4().hex


# ── Store row ⇄ record ───────────────────────────────────────────────


def record_from_row(row: NotifierRow) -> NotifierRecord:
    """Give a stored row its types.

    Raises:
        StoreCorruptError: When the row cannot be read back. The message
            never includes stored values, and the Pydantic error is not
            chained — its text echoes the input, which holds secrets.
    """
    if row.type != _WEBHOOK_TYPE:
        raise StoreCorruptError(f"Notifier {row.id}: unknown type {row.type!r}")
    try:
        return WebhookRecord(
            id=row.id,
            name=row.name,
            enabled=row.enabled,
            relays=_RELAYS_ADAPTER.validate_python(row.relays),
            settings=WebhookSettings.model_validate_json(row.settings_json),
            secrets=WebhookSecrets.model_validate_json(row.secrets_json),
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
    except ValidationError as exc:
        raise StoreCorruptError(
            f"Notifier {row.id}: stored configuration is invalid "
            f"({exc.error_count()} validation error(s))"
        ) from None


def row_from_record(record: NotifierRecord) -> NotifierRow:
    return NotifierRow(
        id=record.id,
        type=_WEBHOOK_TYPE,
        name=record.name,
        enabled=record.enabled,
        relays=None if record.relays is None else list(record.relays),
        settings_json=record.settings.model_dump_json(),
        secrets_json=record.secrets.model_dump_json(),
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def load_records(rows: list[NotifierRow]) -> list[NotifierRecord]:
    return [record_from_row(row) for row in rows]


# ── API payload → record ─────────────────────────────────────────────


def _without_orphan_header_value(
    settings: WebhookSettings, secrets: WebhookSecrets,
) -> WebhookSecrets:
    """Drop the header value when there is no header to send it with."""
    if settings.headerName is None and secrets.headerValue is not None:
        return WebhookSecrets(secret=secrets.secret, headerValue=None)
    return secrets


def record_from_create(
    payload: NotifierCreate, *, notifier_id: str, now: str,
) -> NotifierRecord:
    return WebhookRecord(
        id=notifier_id,
        name=payload.name,
        enabled=payload.enabled,
        relays=payload.relays,
        settings=payload.settings,
        secrets=_without_orphan_header_value(payload.settings, payload.secrets),
        created_at=now,
        updated_at=now,
    )


def apply_patch(
    record: NotifierRecord, patch: NotifierPatch, *, now: str,
) -> NotifierRecord:
    """Return *record* with *patch* applied. Omitted fields are kept.

    Secrets: omitted = keep, a value = replace, explicit null = clear
    (``model_fields_set`` tells omitted from null).
    """
    settings = patch.settings if patch.settings is not None else record.settings

    secrets = record.secrets
    if patch.secrets is not None:
        header_value = (
            patch.secrets.headerValue
            if "headerValue" in patch.secrets.model_fields_set
            else secrets.headerValue
        )
        secrets = WebhookSecrets(
            secret=patch.secrets.secret or secrets.secret,
            headerValue=header_value,
        )

    return WebhookRecord(
        id=record.id,
        name=patch.name if patch.name is not None else record.name,
        enabled=patch.enabled if patch.enabled is not None else record.enabled,
        relays=patch.relays if "relays" in patch.model_fields_set else record.relays,
        settings=settings,
        secrets=_without_orphan_header_value(settings, secrets),
        created_at=record.created_at,
        updated_at=now,
    )


# ── Record → API view ────────────────────────────────────────────────


def _secret_status(value: str | None) -> SecretStatus:
    if not value:
        return SecretStatus(isSet=False, hint=None)
    hint = value[-_HINT_LENGTH:] if len(value) >= _HINT_MIN_SECRET_LENGTH else None
    return SecretStatus(isSet=True, hint=hint)


def to_view(record: NotifierRecord) -> NotifierView:
    """Build the API representation. Secrets become ``SecretStatus`` only."""
    return WebhookNotifierView(
        id=record.id,
        type="webhook",
        name=record.name,
        enabled=record.enabled,
        relays=record.relays,
        settings=record.settings,
        secrets=WebhookSecretsView(
            secret=_secret_status(record.secrets.secret),
            headerValue=_secret_status(record.secrets.headerValue),
        ),
        createdAt=record.created_at,
        updatedAt=record.updated_at,
    )


# ── Record → notifier instance, and live reload ──────────────────────


def build_notifier(record: NotifierRecord) -> BaseNotifier:
    return WebhookNotifier(
        WebhookConfig(
            url=record.settings.url,
            secret=record.secrets.secret,
            header_name=record.settings.headerName or "",
            header_value=record.secrets.headerValue or "",
        ),
        instance_label=record.id,
        display_name=record.name,
    )


def applies_to_relay(record: NotifierRecord, relay_name: str) -> bool:
    """True when *relay_name* is in the notifier's scope (enabled or not)."""
    return record.relays is None or relay_name in record.relays


def notifiers_for_relay(
    records: Iterable[NotifierRecord], relay_name: RelayName,
) -> list[BaseNotifier]:
    """Build the notifiers one relay dispatches to: enabled and in scope."""
    return [
        build_notifier(record)
        for record in records
        if record.enabled and applies_to_relay(record, relay_name)
    ]


def paused_notifiers_for_relay(
    records: Iterable[NotifierRecord], relay_name: RelayName,
) -> list[PausedNotifier]:
    """List the notifiers in a relay's scope that are turned off.

    The deliveries db records them as skipped for each delivery.
    """
    return [
        PausedNotifier(id=record.id, name=record.name)
        for record in records
        if not record.enabled and applies_to_relay(record, relay_name)
    ]


def apply_notifiers(
    relays: Iterable["BrokerRelay"], records: list[NotifierRecord],
) -> None:
    """Swap every relay's notifier list for one built from *records*.

    Every list is built before any is assigned, so a failure leaves all
    relays on their previous notifiers. Each relay gets a NEW list — the
    old one is never mutated, so a poll cycle or listener send that
    already took its reference finishes with the notifiers it started
    with, and the next one sees the new set. The same holds for
    ``relay.paused_notifiers``.

    Must be called from the event-loop thread.
    """
    targets = list(relays)
    built = [
        (
            notifiers_for_relay(records, relay.name),
            paused_notifiers_for_relay(records, relay.name),
        )
        for relay in targets
    ]
    for relay, (notifiers, paused) in zip(targets, built, strict=True):
        relay.notifiers = notifiers
        relay.paused_notifiers = paused


# ── One-time import from env ─────────────────────────────────────────


def _relay_prefix(relay_name: str) -> str:
    return f"{relay_name.upper()}_"


def _notifier_env_var_names() -> list[str]:
    names = ["NOTIFIERS"]
    for cls in REGISTRY.values():
        names.extend(cls.required_env_vars())
        names.extend(cls.optional_env_vars())
    return names


def _set_notifier_env_vars(prefix: str) -> list[str]:
    """Names of the notifier env vars set under exactly *prefix*.

    ``get_env`` without a prefix reads the one named var, so a generic var
    is never mistaken for a relay-specific one.
    """
    return [
        f"{prefix}{var}"
        for var in _notifier_env_var_names()
        if get_env(f"{prefix}{var}")
    ]


def _env_webhook_configs(prefix: str) -> list[WebhookConfig]:
    """Resolve the env-defined notifiers for one prefix, as the registry would."""
    configs: list[WebhookConfig] = []
    for name in configured_notifier_names(prefix):
        if name != WebhookNotifier.name:
            raise SystemExit(
                f"Cannot import notifier {name!r} from env into the web console "
                "store — this backend has no importer"
            )
        configs.append(WebhookNotifier.env_config(prefix))
    return configs


def _record_from_env_config(
    config: WebhookConfig, relays: list[RelayName] | None, *, now: str,
) -> NotifierRecord:
    scope = "all relays" if relays is None else ", ".join(relays)
    try:
        # An env config may omit the target while DEBUG_WEBHOOK_PATH is set.
        # The store needs a destination, so record where it actually sends.
        settings = WebhookSettings(
            url=config.url or debug_webhook_url(),
            headerName=config.header_name or None,
        )
        secrets = WebhookSecrets(
            secret=config.secret,
            headerValue=config.header_value or None,
        )
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
            for err in exc.errors(include_input=False, include_url=False)
        )
        raise SystemExit(
            f"Cannot import the env-defined webhook notifier for {scope} into "
            f"the web console store — {problems}"
        ) from None
    return WebhookRecord(
        id=new_notifier_id(),
        name="Webhook" if relays is None else f"Webhook ({scope})",
        enabled=True,
        relays=relays,
        settings=settings,
        secrets=_without_orphan_header_value(settings, secrets),
        created_at=now,
        updated_at=now,
    )


def records_from_env(
    relay_names: list[RelayName], *, now: str,
) -> list[NotifierRecord]:
    """Translate the env notifier configuration into store records.

    Mirrors the registry's resolution (relay prefix, then the generic
    fallback):

    * A relay with no relay-prefixed notifier var uses the generic config.
      If every configured relay does, that config becomes one notifier for
      **all relays**; otherwise it is scoped to the relays that use it.
    * A relay with any relay-prefixed notifier var gets its own notifier,
      scoped to that relay.
    * With no relay configured, the generic config is imported for all
      relays.

    Suffixed vars (``…_2``) are not imported: the registry never loads them.

    Raises:
        SystemExit: When the env config is incomplete or cannot be stored.
    """
    scoped: list[tuple[WebhookConfig, list[RelayName] | None]] = []
    if not relay_names:
        scoped.extend((config, None) for config in _env_webhook_configs(""))
    else:
        generic_relays = [
            name for name in relay_names
            if not _set_notifier_env_vars(_relay_prefix(name))
        ]
        specific_relays = [name for name in relay_names if name not in generic_relays]
        if generic_relays:
            scope = None if not specific_relays else generic_relays
            scoped.extend((config, scope) for config in _env_webhook_configs(""))
        for name in specific_relays:
            scoped.extend(
                (config, [name]) for config in _env_webhook_configs(_relay_prefix(name))
            )
    return [
        _record_from_env_config(config, relays, now=now) for config, relays in scoped
    ]


def load_records_at_startup(
    relay_names: list[RelayName], db_path: str | None = None,
) -> list[NotifierRecord]:
    """Return the stored notifiers, importing them from env on first boot.

    The import runs once, ever: after it, the store is the source of truth
    and notifier env vars are ignored (a warning names the ones still set).

    Blocking (SQLite) — call before the event loop starts serving, or from
    a worker thread.

    Raises:
        SystemExit: On an incomplete env config during the import, or a
            stored row that cannot be read back.
    """
    with connect(db_path) as conn:
        if not is_seeded(conn):
            now = now_iso()
            imported = records_from_env(relay_names, now=now)
            if seed_notifiers(conn, [row_from_record(r) for r in imported], now):
                log.info(
                    "Web console: imported %d notifier(s) from env — the config "
                    "store is now the source of truth for notifiers",
                    len(imported),
                )
        else:
            ignored = _set_notifier_env_vars("")
            for name in relay_names:
                ignored.extend(_set_notifier_env_vars(_relay_prefix(name)))
            if ignored:
                log.warning(
                    "Web console is enabled — notifiers come from its config "
                    "store, so these env vars are ignored and can be removed: %s",
                    ", ".join(ignored),
                )
        try:
            return load_records(list_notifiers(conn))
        except StoreCorruptError as exc:
            raise SystemExit(f"Web console config store is corrupted — {exc}") from exc


# ── Test delivery ────────────────────────────────────────────────────


def send_test(record: NotifierRecord, relay_name: RelayName) -> NotifierTestResult:
    """Deliver one clearly-marked test payload and report what happened.

    The payload carries no trades, so a receiver that books trades cannot
    record a fake one. It bypasses ``notify()`` on purpose: no retries, no
    audit-log entry and no alert email for a test.

    Blocking (HTTP, up to the notifier's timeout) — call from a worker thread.
    Never raises.
    """
    sent_at = now_iso()
    payload = WebhookPayloadTrades(
        relay=relay_name,
        data=[],
        errors=[
            f"RelayPort test delivery sent {sent_at} from the web console — "
            "not a real error, and this payload carries no trades."
        ],
    )
    started = time.monotonic()
    ok = False
    try:
        build_notifier(record).send(payload)
    except httpx.HTTPStatusError as exc:
        response = exc.response
        detail = f"HTTP {response.status_code} {response.reason_phrase}".strip()
        context = safe_http_error_context(response)
        if context:
            detail = f"{detail} — {context}"
        log.info("Test delivery rejected: HTTP %d", response.status_code)
    except httpx.HTTPError as exc:
        # Type only: the message of a transport error embeds the full URL.
        detail = f"Could not reach the destination ({type(exc).__name__})"
        log.info("Test delivery failed: %s", type(exc).__name__)
    except Exception:
        log.exception("Test delivery failed unexpectedly")
        detail = "Unexpected error — see the relay logs"
    else:
        ok = True
        detail = "Delivered"
    return NotifierTestResult(
        ok=ok,
        detail=detail,
        durationMs=int((time.monotonic() - started) * 1000),
    )
