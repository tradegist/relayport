"""RelayPort CLI — project-specific configuration.

Sets up CoreConfig and exposes project-specific helpers used by
project-specific commands (poll, test_webhook).
"""

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from cli.core import CoreConfig, die, env, set_config
from relay_core.console.notifiers import now_iso, records_from_env
from relay_core.console.settings import get_console_password, is_web_console_enabled
from relay_core.notifier import validate_notifier_env
from relay_core.registry import get_relay_names

PROJECT_DIR = Path(__file__).resolve().parent.parent
PROJECT_NAME = "relayport"
REMOTE_DIR = f"/opt/{PROJECT_NAME}"


# ── Project-specific helpers ─────────────────────────────────────────


def _compose_env():
    """Compute derived env vars for docker compose commands."""
    env_vars: dict[str, str] = {}

    # DEBUG_REPLICAS: auto-enable debug service when DEBUG_WEBHOOK_PATH is set
    if os.environ.get("DEBUG_WEBHOOK_PATH", "").strip():
        env_vars["DEBUG_REPLICAS"] = "1"

    return env_vars


def _droplet_size():
    override = os.environ.get("DROPLET_SIZE", "")
    if override:
        return override
    # Poller-only needs minimal resources
    return "s-1vcpu-512mb"


def _env_notifier_import_warnings() -> list[str]:
    """Web console on: warn, never block, when the first-boot import would fail.

    On its first boot with the console on, the relays service imports the
    env notifier config into the console store (``records_from_env``) and
    exits if that fails. Once the store is seeded, the env notifier vars are
    ignored. The CLI cannot see whether the remote store is seeded, so a
    failure here is a warning, not a pre-deploy error.
    """
    try:
        relay_names = get_relay_names()
    except SystemExit as exc:
        # Not about the import: the registry rejects RELAYS on every boot.
        return [f"{exc} — the relays service will not start"]
    try:
        records_from_env(relay_names, now=now_iso())
    except SystemExit as exc:
        return [
            f"{exc}\n"
            "  On its first boot with WEB_CONSOLE_ENABLED on, the relays service "
            "imports the env notifier config into the web console store, and it "
            "will not start while that import fails. If the store was seeded on "
            "an earlier boot, the env notifier vars are ignored and this can be "
            "disregarded; otherwise fix .env / .env.relays and sync again."
        ]
    return []


def _pre_sync_hook() -> list[str]:
    # Web console on: notifiers live in the console's config store, so the
    # env notifier vars are only read by the one-time first-boot import —
    # checked as a warning, which sync prints at the end. The console
    # password is validated: the relay refuses to boot without it.
    try:
        console_enabled = is_web_console_enabled()
        if console_enabled:
            get_console_password()
    except SystemExit as exc:
        die(f"{exc} — check .env")
    if console_enabled:
        return _env_notifier_import_warnings()

    # Validate notifiers for each configured relay (prefix fallback to generic)
    relays_raw = os.environ.get("RELAYS", "").strip()
    if relays_raw:
        for name in relays_raw.split(","):
            name = name.strip().lower()
            if name:
                validate_notifier_env(prefix=f"{name.upper()}_")
    else:
        validate_notifier_env()
    return []


_RELAY_URLS: dict[str, str] = {
    "local": "http://localhost:15001",
}


def get_relay_env() -> str:
    """Return 'local' or 'prod' based on RELAY_ENV / DEFAULT_CLI_ENV."""
    return (
        os.environ.get("RELAY_ENV")
        or os.environ.get("DEFAULT_CLI_ENV")
        or "prod"
    )


def relay_api(path: str, method: str = "POST", data: dict[str, object] | None = None) -> Any:
    relay_env = get_relay_env()
    base_url = _RELAY_URLS.get(relay_env)
    if base_url:
        url = f"{base_url}{path}"
    else:
        domain = env("SITE_DOMAIN")
        url = f"https://{domain}{path}"
    token = env("API_TOKEN")
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if body:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        content = e.read().decode()
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            die(f"Request failed ({e.code}): {content}")


# ── CoreConfig for RelayPort project ──────────────────────────────

_CONFIG = CoreConfig(
    project_name=PROJECT_NAME,
    project_dir=PROJECT_DIR,
    terraform_vars={
        "do_token": "DO_API_TOKEN",
        "droplet_size": "DROPLET_SIZE",
        "site_domain": "SITE_DOMAIN",
    },
    required_env=[
        "DO_API_TOKEN",
        "API_TOKEN",
        "MD_API_TOKEN",
    ],
    service_map={
        "caddy": "caddy",
        "relays": "relays",
        "market_data": "market_data",
        "debug": "debug",
    },
    compose_env_fn=_compose_env,
    size_selector_fn=_droplet_size,
    route_prefixes=["/relays", "/debug", "/v1/market-data"],
    pre_sync_hook=_pre_sync_hook,
    # Env vars stripped from the subprocess env when `_run_checks` runs
    # typecheck/lint/test/e2e. Currently scoped to the Resend / alert-email
    # credentials that triggered the original incident — a test that hits
    # the real `send_alert` code path is now a no-op even if `.env`
    # contains real keys.
    #
    # Webhook credentials (`TARGET_WEBHOOK_URL`, `WEBHOOK_SECRET`, and
    # per-relay prefixed variants like `IBKR_TARGET_WEBHOOK_URL`) are NOT
    # listed here. Today every webhook unit test in `test_webhook.py`
    # patches `notifier.webhook.httpx.post`, so a real POST is not
    # reachable. If that ever stops being true, either enumerate the
    # prefixed names or extend `CoreConfig.test_env_strip` to support
    # suffix/prefix matching — a flat list of exact names can't cover
    # arbitrary per-relay prefixes generically.
    test_env_strip=[
        "RESEND_API_KEY",
        "ALERT_REPORT_EMAIL_TO",
        "ALERT_EMAIL_FROM",
    ],
)

set_config(_CONFIG)

