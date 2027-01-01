"""One-time import of the env-defined notifiers into the console db.

Runs on the first boot with the web console on. From then on the store is
the source of truth and the notifier env vars are ignored.

The imported notifiers belong to the owner of the relays env defines: the
admin.
"""

import logging

from pydantic import ValidationError

from relay_core.console_db.connection import connect
from relay_core.console_db.notifiers import (
    OwnedNotifiers,
    StoreCorruptError,
    is_seeded,
    seed_notifiers,
)
from relay_core.env import get_env
from relay_core.notifier import REGISTRY, configured_notifier_names
from relay_core.owner_id import OwnerId
from relay_core.relay_id import env_relay_id
from shared import RelayName

from .debug_inbox import debug_webhook_url
from .records import (
    NotifierRecord,
    load_records,
    new_notifier_id,
    now_iso,
    row_from_record,
)
from .webhook.notifier import WebhookConfig, WebhookNotifier
from .webhook.record import WebhookRecord
from .webhook.settings import WebhookSecrets, WebhookSettings, without_orphan_header_value

log = logging.getLogger("notifier.env_import")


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
                f"Cannot import notifier {name!r} from env into the console db "
                "— this backend has no importer"
            )
        configs.append(WebhookNotifier.env_config(prefix))
    return configs


def _record_from_env_config(
    config: WebhookConfig,
    relay_names: list[RelayName] | None,
    *,
    now: str,
    owner_id: OwnerId,
) -> WebhookRecord:
    scope = "all relays" if relay_names is None else ", ".join(relay_names)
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
            f"the console db — {problems}"
        ) from None
    return WebhookRecord(
        id=new_notifier_id(),
        owner_id=owner_id,
        name="Webhook" if relay_names is None else f"Webhook ({scope})",
        enabled=True,
        # A relay defined in env has its env name as id.
        relays=None if relay_names is None else [env_relay_id(n) for n in relay_names],
        settings=settings,
        secrets=without_orphan_header_value(settings, secrets),
        created_at=now,
        updated_at=now,
        turned_on_at=now,
        relayport_pause=None,
    )


def records_from_env(
    relay_names: list[RelayName], *, now: str, owner_id: OwnerId,
) -> list[WebhookRecord]:
    """Translate the env notifier configuration into *owner_id*'s store records.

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
        _record_from_env_config(config, relays, now=now, owner_id=owner_id)
        for config, relays in scoped
    ]


def load_records_at_startup(
    relay_names: list[RelayName], owner_id: OwnerId, db_path: str | None = None,
) -> list[NotifierRecord]:
    """Return *owner_id*'s stored notifiers, importing them from env on first boot.

    *owner_id* is the owner of the relays env defines. The import runs
    once, ever: after it, the store is the source of truth and notifier env
    vars are ignored (a warning names the ones still set).

    Blocking (SQLite) — call before the event loop starts serving, or from
    a worker thread.

    Raises:
        SystemExit: On an incomplete env config during the import, or a
            stored row that cannot be read back.
    """
    with connect(db_path) as conn:
        if not is_seeded(conn):
            now = now_iso()
            imported = records_from_env(relay_names, now=now, owner_id=owner_id)
            if seed_notifiers(conn, owner_id, [row_from_record(r) for r in imported], now):
                log.info(
                    "Web console: imported %d notifier(s) from env — the console "
                    "db is now the source of truth for notifiers",
                    len(imported),
                )
        else:
            ignored = _set_notifier_env_vars("")
            for name in relay_names:
                ignored.extend(_set_notifier_env_vars(_relay_prefix(name)))
            if ignored:
                log.warning(
                    "Web console is enabled — notifiers come from the console "
                    "db, so these env vars are ignored and can be removed: %s",
                    ", ".join(ignored),
                )
        try:
            return load_records(OwnedNotifiers(conn, owner_id).list_notifiers())
        except StoreCorruptError as exc:
            raise SystemExit(f"The console db is corrupted — {exc}") from exc
