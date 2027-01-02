"""RelayPort CLI — project-specific configuration.

Sets up CoreConfig and exposes project-specific helpers used by
project-specific commands (poll, test_webhook).
"""

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cli.core import CoreConfig, config, die, env, set_config
from cli.encryption_key_files import KEY_DIRS, check_droplet_key, find_key_files_to_push
from cli.env_files import read_env_file
from integrations.google.console.settings import (
    GoogleSignInSettings,
    get_google_sign_in_settings,
)
from relay_core.console.auth.settings import get_admin_sign_in_name, get_console_password
from relay_core.console.settings import LOCAL_HOST, PUBLIC_URL_VAR, is_web_console_enabled
from relay_core.notifier import validate_notifier_env
from relay_core.notifier.env_import import records_from_env
from relay_core.notifier.records import now_iso
from relay_core.owner_id import OwnerId
from relay_core.registry import get_relay_names

PROJECT_DIR = Path(__file__).resolve().parent.parent
PROJECT_NAME = "relayport"
REMOTE_DIR = f"/opt/{PROJECT_NAME}"

# Web console UI (services/console_ui): its source, and the gitignored bundle
# the CLI builds from it and ships. The droplet never runs Node.
CONSOLE_DIR = "services/console_ui"
CONSOLE_BUNDLE_DIR = f"{CONSOLE_DIR}/dist"
# Compose profiles of the `console` and `user_code_sandbox` services in
# docker-compose.yml.
CONSOLE_PROFILE = "console"
USER_CODE_SANDBOX_PROFILE = "user-code-sandbox"

# The only env vars the bundle build may see. The CLI's own environment
# holds everything from .env (API tokens, webhook secrets, broker
# credentials); none of it belongs in a process that runs third-party build
# tooling, and Vite would embed any VITE_* variable into the public bundle.
_BUILD_ENV_KEEP = (
    "PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
    "NODE_EXTRA_CA_CERTS",
)
_BUILD_ENV_KEEP_PREFIXES = ("npm_config_", "NPM_CONFIG_")


# ── Project-specific helpers ─────────────────────────────────────────


def _compose_env():
    """Compute derived env vars for docker compose commands."""
    env_vars: dict[str, str] = {}

    # DEBUG_REPLICAS: auto-enable debug service when DEBUG_WEBHOOK_PATH is set
    if os.environ.get("DEBUG_WEBHOOK_PATH", "").strip():
        env_vars["DEBUG_REPLICAS"] = "1"

    return env_vars


def _get_droplet_google_settings() -> GoogleSignInSettings | None:
    """Return what Google sign-in needs on the droplet, or None without a client.

    Google sends people back to CONSOLE_PUBLIC_URL, so a local address there
    is refused.

    Raises:
        SystemExit: When a setting is missing or invalid.
    """
    settings = get_google_sign_in_settings()
    if settings is not None and urlsplit(settings.console_url).hostname == LOCAL_HOST:
        raise SystemExit(
            f"{PUBLIC_URL_VAR} is a {LOCAL_HOST} address — set the droplet's own in .env, such "
            "as https://trade.example.com, and the local one in .env.local"
        )
    return settings


def _compose_profiles() -> str:
    """COMPOSE_PROFILES for the droplet, comma-separated.

    The console UI runs only when the web console is on, and the user code sandbox
    only when a Google OAuth client is set as well: it runs the code of Google
    Sheet notifiers, and a deployment without them must not spend memory on it.
    The client's id and secret are in .env.relays, which ``load_env()`` reads.
    """
    try:
        if not is_web_console_enabled():
            return ""
        google_settings = _get_droplet_google_settings()
    except SystemExit as exc:
        die(f"{exc} — check .env and .env.relays")
    profiles = [CONSOLE_PROFILE]
    if google_settings is not None:
        profiles.append(USER_CODE_SANDBOX_PROFILE)
    return ",".join(profiles)


def _build_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key in _BUILD_ENV_KEEP or key.startswith(_BUILD_ENV_KEEP_PREFIXES)
    }


def _build_console_bundle() -> None:
    """Build the web console bundle into ``CONSOLE_BUNDLE_DIR``.

    Runs on every file-syncing deploy, whether or not the console is enabled:
    the bundle is then always on the droplet, so turning
    ``WEB_CONSOLE_ENABLED`` on later needs only ``make sync``.

    ``npm ci`` installs exactly what ``package-lock.json`` pins, so the bundle
    does not depend on whatever ``node_modules`` held before.
    """
    if not shutil.which("npm"):
        die("npm is required to build the web console bundle "
            "(install Node.js 20.19+ or 22.12+ — https://nodejs.org)")
    console_dir = PROJECT_DIR / CONSOLE_DIR
    build_env = _build_env()
    for step in (["npm", "ci"], ["npm", "run", "build"]):
        result = subprocess.run(step, cwd=console_dir, env=build_env)
        if result.returncode != 0:
            die(f"Web console build failed: `{' '.join(step)}` in {CONSOLE_DIR}/ "
                f"exited with status {result.returncode} (output above)")
    if not (PROJECT_DIR / CONSOLE_BUNDLE_DIR / "index.html").is_file():
        die(f"Web console build produced no {CONSOLE_BUNDLE_DIR}/index.html")


def _droplet_size():
    override = os.environ.get("DROPLET_SIZE", "")
    if override:
        return override
    # Poller-only needs minimal resources
    return "s-1vcpu-512mb"


def _env_notifier_import_warnings() -> list[str]:
    """Web console on: warn, never block, when the first-boot import would fail.

    On its first boot with the console on, the relays service imports the
    env notifier config into the console db (``records_from_env``) and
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
        # Nothing is stored: any owner does for a dry run.
        records_from_env(relay_names, now=now_iso(), owner_id=OwnerId("dry-run"))
    except SystemExit as exc:
        return [
            f"{exc}\n"
            "  On its first boot with WEB_CONSOLE_ENABLED on, the relays service "
            "imports the env notifier config into the console db, and it "
            "will not start while that import fails. If the console db was seeded "
            "on an earlier boot, the env notifier vars are ignored and this can be "
            "disregarded; otherwise fix .env / .env.relays and sync again."
        ]
    return []


def _console_public_url_warnings(google_settings: GoogleSignInSettings | None) -> list[str]:
    """Warn about a console address on another domain than SITE_DOMAIN.

    It can be right, but with a wrong one every sign-in fails after people
    gave Google their consent.
    """
    if google_settings is None:
        return []
    host = urlsplit(google_settings.console_url).hostname
    site_domain = env("SITE_DOMAIN", "").strip().lower()
    if site_domain and host != site_domain:
        return [
            f"{PUBLIC_URL_VAR} is not on SITE_DOMAIN. Google sends people back to "
            f"{PUBLIC_URL_VAR}: check that the web console is really opened there."
        ]
    return []


# What anyone on the internet can try against the droplet, with nothing to
# slow them down: the two bearer tokens, and the path of the debug inbox, which
# is its only protection. `openssl rand -hex 16` gives 32 characters.
MIN_DROPLET_SECRET_LENGTH = 32
_DROPLET_SECRETS = ("API_TOKEN", "MD_API_TOKEN", "DEBUG_WEBHOOK_PATH")


def check_droplet_secrets_are_long_enough() -> None:
    """Refuse a token or a debug inbox path of the droplet that could be guessed.

    One that is not set is not looked at: whether it is required is checked
    elsewhere. The message gives neither the value nor its length, only the
    minimum.

    Raises:
        SystemExit: When one is set and shorter than ``MIN_DROPLET_SECRET_LENGTH``.
    """
    for name in _DROPLET_SECRETS:
        length = len(os.environ.get(name, "").strip())
        if 0 < length < MIN_DROPLET_SECRET_LENGTH:
            raise SystemExit(
                f"{name} is shorter than {MIN_DROPLET_SECRET_LENGTH} characters, and anyone "
                "can try values against the droplet: use a random one, such as the output "
                "of `openssl rand -hex 32`"
            )


def _pre_sync_hook() -> list[str]:
    try:
        check_droplet_secrets_are_long_enough()
    except SystemExit as exc:
        die(f"{exc} — check .env")
    # Web console on: notifiers live in the console db, so the
    # env notifier vars are only read by the one-time first-boot import —
    # checked as a warning, which sync prints at the end. The admin's login
    # (CONSOLE_USER, CONSOLE_PASSWORD) and the Google sign-in settings are
    # validated: the relay refuses to boot with an invalid one.
    google_settings: GoogleSignInSettings | None = None
    try:
        console_enabled = is_web_console_enabled()
        if console_enabled:
            get_admin_sign_in_name()
            get_console_password()
            google_settings = _get_droplet_google_settings()
    except SystemExit as exc:
        die(f"{exc} — check .env and .env.relays")
    if console_enabled:
        return _console_public_url_warnings(google_settings) + _env_notifier_import_warnings()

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


_LOCAL_API_BASE_URL = "http://localhost:15001"
_CLI_ENVS = ("local", "prod")


def validate_cli_env(value: str, source: str) -> str:
    """Return *value* if it names a stack, exit otherwise. *source* is named in the error."""
    if value not in _CLI_ENVS:
        raise SystemExit(
            f"Invalid {source}={value!r} — must be one of: {', '.join(_CLI_ENVS)}"
        )
    return value


def get_cli_env() -> str:
    """Return the stack a CLI command targets: ``local`` or ``prod``.

    Read from CLI_ENV (set per command by ``make <target> ENV=...``), then
    DEFAULT_CLI_ENV in .env.droplet, in .env or in the environment, then
    ``prod``. Any other value exits: a typo must not send a command to the
    droplet.

    Reads the two files without loading them: the answer decides which env
    files the command loads (``env_files.load_env_of_stack``).
    """
    project_dir = config().project_dir
    for name, variables in (
        ("CLI_ENV", os.environ),
        ("DEFAULT_CLI_ENV", read_env_file(project_dir / ".env.droplet")),
        ("DEFAULT_CLI_ENV", read_env_file(project_dir / ".env")),
        ("DEFAULT_CLI_ENV", os.environ),
    ):
        value = variables.get(name, "").strip()
        if value:
            return validate_cli_env(value, source=name)
    return "prod"


def call_relayport_api(
    path: str,
    *,
    cli_env: str,
    method: str = "POST",
    data: dict[str, object] | None = None,
    not_found_hint: str | None = None,
) -> Any:
    """Call the RelayPort HTTP API and return the parsed JSON body, error bodies included.

    *cli_env* (``local`` or ``prod``) is the stack to call: the one whose env
    files the caller loaded. *not_found_hint* replaces the generic message when
    the route itself does not exist (a 404 without a JSON body).
    """
    validate_cli_env(cli_env, source="cli_env")
    if cli_env == "local":
        url = f"{_LOCAL_API_BASE_URL}{path}"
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
            if e.code == 404 and not_found_hint:
                die(not_found_hint)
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
        "console": "console",
        "user_code_sandbox": "user_code_sandbox",
    },
    compose_profiles_fn=_compose_profiles,
    compose_env_fn=_compose_env,
    size_selector_fn=_droplet_size,
    route_prefixes=["/relays", "/debug", "/v1/market-data", "/console"],
    pre_sync_hook=_pre_sync_hook,
    build_artifacts_fn=_build_console_bundle,
    artifact_dirs=[CONSOLE_BUNDLE_DIR],
    secret_dir=KEY_DIRS["prod"],
    secret_files_fn=find_key_files_to_push,
    check_droplet_secret_files_fn=check_droplet_key,
    # Env vars stripped from the subprocess env when `_run_checks` runs
    # typecheck/lint/test/e2e. Currently scoped to the Resend / alert-email
    # credentials that triggered the original incident — a test that hits
    # the real `send_alert` code path is now a no-op even if `.env`
    # contains real keys.
    #
    # Webhook credentials (`TARGET_WEBHOOK_URL`, `WEBHOOK_SECRET`, and
    # per-relay prefixed variants like `IBKR_TARGET_WEBHOOK_URL`) are NOT
    # listed here. Today every webhook unit test in `notifier/webhook/`
    # patches `notifier.webhook.notifier.post_to_receiver` or names its own
    # address on this machine, so no configured one is reached. If that ever stops being true, either enumerate the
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

