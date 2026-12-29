"""Project-agnostic CLI helpers for DO droplet + Docker Compose projects.

Every helper here is generic — no project-specific logic.
Project-specific config is injected via ``CoreConfig``.
"""

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn, cast, overload

_UNSET = object()
_VALID_DEPLOY_MODES = ("standalone", "shared")
# Docker network names: start with alphanumeric, then alphanumeric/_/./- only.
# Matches the moby/moby validator; we enforce it locally to keep injected
# shell metacharacters out of remote `docker network ...` invocations.
_DOCKER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")


# ── CoreConfig ──────────────────────────────────────────────────────

@dataclass
class CoreConfig:
    """Project-specific configuration consumed by all core CLI commands."""

    project_name: str
    """Used for droplet/snapshot naming, SSH key default, etc."""

    project_dir: Path
    """Root of the project repository (absolute path)."""

    terraform_vars: dict[str, str]
    """Mapping of TF_VAR_name → env-var-key. Values are resolved via ``env()``
    at call time. Use ``env(key, "")`` for optional vars."""

    required_env: list[str]
    """Env vars that must be set for standalone deploy."""

    service_map: dict[str, str]
    """Alias → Docker Compose service name mapping for ``sync`` command."""

    post_deploy_message: str = ""
    """Printed after standalone deploy completes (e.g. '2. Open VNC for 2FA')."""

    post_resume_message: str = ""
    """Printed after resume completes (e.g. 'Open VNC to complete 2FA')."""

    compose_profiles_fn: Callable[[], str] | None = None
    """Optional callback returning COMPOSE_PROFILES value (e.g. 'poller2')."""

    compose_env_fn: Callable[[], dict[str, str]] | None = None
    """Optional callback returning extra env vars to prepend to docker compose
    commands (e.g. ``{'POLLER_REPLICAS': '0'}``). Shell env vars override
    anything in ``.env``, so this is used for derived values."""

    size_selector_fn: Callable[[], str] | None = None
    """Optional callback returning droplet size slug for resume.
    If None, defaults to 's-1vcpu-1gb'."""

    route_prefixes: list[str] = field(default_factory=list)
    """Expected path prefixes for Caddy site snippets (e.g. ['/ibkr']).
    If set, deploy validates that all ``handle`` directives in
    ``infra/caddy/sites/*.caddy`` start with one of these prefixes."""

    test_env_strip: list[str] = field(default_factory=list)
    """Env var names to remove from the subprocess environment when
    ``_run_checks`` invokes ``make typecheck`` / ``lint`` / ``test`` / ``e2e``.

    The CLI's ``load_env()`` populates ``os.environ`` from ``.env`` before
    running pre-deploy checks, which means any subprocess started during
    that phase inherits real production credentials. List names that would
    cause real external IO if a test bug accidentally reached the
    real code path (Resend keys, webhook URLs, API tokens, etc.). Tests
    that legitimately need these values should mock the IO instead."""

    pre_sync_hook: Callable[[], list[str]] | None = None
    """Optional callback run before sync and deploy (e.g. validate poller-2 env).

    Calls ``die()`` on a problem that must block the command. Returns warnings
    that must not block it; ``pre_sync_checks`` prints them after all other
    output, so the pre-deploy checks and the image build cannot scroll them
    away."""

    build_artifacts_fn: Callable[[], None] | None = None
    """Optional callback that builds the gitignored directories listed in
    ``artifact_dirs`` (e.g. a frontend bundle).

    Run as the last pre-deploy check — after typecheck, lint and tests, and
    before anything is transferred or provisioned — so a failed build stops
    the deploy with the droplet untouched. Calls ``die()`` on a problem."""

    artifact_dirs: list[str] = field(default_factory=list)
    """Built directories to ship, relative to ``project_dir``
    (e.g. ``['services/web/dist']``).

    The main rsync follows ``.gitignore`` and so skips build output; each
    directory listed here is sent by its own rsync to the same relative path
    on the droplet. It is the only way gitignored content reaches the droplet
    — nothing is built there."""

    secret_dir: str = ""
    """Gitignored directory of secret files, relative to ``project_dir``
    (e.g. ``'.secrets'``). It has the same relative path on the droplet, where
    a container mounts it. The main rsync neither sends nor deletes it: its
    files are pushed by ``secret_files.push_secret_files``."""

    secret_files_fn: Callable[[], list[str]] | None = None
    """Optional callback that checks the local files of ``secret_dir`` and
    returns the names to push, in the order to push them. Returns an empty
    list when the current configuration needs none, and calls ``die()`` when
    a needed file is missing or not usable."""

    check_droplet_secret_files_fn: Callable[[str, bool], None] | None = None
    """Optional callback that calls ``die()`` when the droplet has secret files
    that the local ones must not replace. Takes the droplet's IP and
    ``strict_host_check`` (see ``ssh_cmd``). Not called when there is nothing
    to push."""

    @property
    def remote_dir(self) -> str:
        return f"/opt/{self.project_name}"

    def compose_profiles(self) -> str:
        if self.compose_profiles_fn:
            return self.compose_profiles_fn()
        return ""

    def compose_env(self) -> str:
        """Return shell env var assignments to prepend to docker compose commands."""
        if self.compose_env_fn:
            env_dict = self.compose_env_fn()
            if env_dict:
                return " ".join(f"{k}='{v}'" for k, v in env_dict.items()) + " "
        return ""

    def droplet_size(self) -> str:
        if self.size_selector_fn:
            return self.size_selector_fn()
        return "s-1vcpu-1gb"


# ── Singleton config ────────────────────────────────────────────────

_config: CoreConfig | None = None


def set_config(cfg: CoreConfig) -> None:
    global _config
    _config = cfg


def config() -> CoreConfig:
    if _config is None:
        raise RuntimeError("CoreConfig not set — call set_config() from cli/__init__.py")
    return _config


@contextlib.contextmanager
def pre_sync_checks() -> Iterator[None]:
    """Run ``pre_sync_hook``, then the body, then print the hook's warnings.

    The warnings come last, so the output of the body cannot scroll them
    away. They are also printed when the body fails, since a warning can
    explain the failure (e.g. a service that does not start).
    """
    hook = config().pre_sync_hook
    warnings = hook() if hook else []
    try:
        yield
    finally:
        for warning in warnings:
            print(f"WARNING: {warning}", file=sys.stderr)


# ── Core subparser registration ─────────────────────────────────────

CORE_MODULES: dict[str, str] = {
    "deploy": "cli.core.deploy",
    "destroy": "cli.core.destroy",
    "pause": "cli.core.pause",
    "resume": "cli.core.resume",
    "sanity-check-deployment": "cli.core.sanity_check",
    "sync": "cli.core.sync",
}


def register_parsers(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Register core subcommands (deploy, destroy, pause, resume, sanity-check-deployment, sync).

    ``deploy`` and ``sync`` accept ``--skip-post-check`` to skip the post-deploy
    claude sanity check; ``sync`` additionally accepts ``--local-files``,
    ``--build``, and ``--skip-e2e``.
    """
    p = sub.add_parser("deploy", help="Deploy infrastructure (Terraform + Docker)")
    p.add_argument("--skip-post-check", action="store_true",
                   help="Skip the post-deploy `claude` sanity check")
    sub.add_parser("destroy", help="Permanently destroy all infrastructure")
    sub.add_parser("pause", help="Snapshot droplet + delete (save costs)")
    sub.add_parser("resume", help="Restore droplet from snapshot")
    sub.add_parser("sanity-check-deployment",
                   help="Run the claude sanity check against the droplet (no sync/deploy)")

    p = sub.add_parser("sync", help="Push .env + restart services")
    p.add_argument("services", nargs="*", help="Services to restart (default: all)")
    p.add_argument("--local-files", action="store_true",
                   help="Rsync files to droplet before restart (implies --build)")
    p.add_argument("--build", action="store_true",
                   help="Rebuild Docker images before restarting")
    p.add_argument("--skip-e2e", action="store_true",
                   help="Skip E2E tests during --local-files pre-deploy checks")
    p.add_argument("--skip-post-check", action="store_true",
                   help="Skip the post-deploy `claude` sanity check")


# ── Generic helpers ─────────────────────────────────────────────────

def die(msg: str) -> NoReturn:
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(1)


def _load_env_file(path: Path) -> None:
    """Load a single .env file into os.environ."""
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        os.environ[key.strip()] = value


def load_env(path: str | Path | None = None) -> None:
    """Load project env files into os.environ.

    When *path* is given, loads that single file.
    Otherwise loads .env.droplet (optional), .env (required),
    and .env.relays (optional) from the project root.
    """
    if path:
        p = Path(path)
        if not p.exists():
            die(f"Env file not found: {p}")
        _load_env_file(p)
        return

    cfg = _config
    project_dir = cfg.project_dir if cfg else Path(".")

    env_path = project_dir / ".env"
    if not env_path.exists():
        die(".env not found. Run 'make setup' or copy env_examples/env to .env")

    for name in (".env.droplet", ".env", ".env.relays"):
        f = project_dir / name
        if f.exists():
            _load_env_file(f)


@overload
def env(key: str) -> str: ...
@overload
def env(key: str, default: str) -> str: ...
def env(key: str, default: str | object = _UNSET) -> str:
    val = os.environ.get(key)
    if val is None:
        if default is _UNSET:
            die(f"{key} is not set in .env or .env.droplet")
        return cast(str, default)
    return val


def require_env(*keys: str) -> None:
    missing = [k for k in keys if not os.environ.get(k)]
    if missing:
        die(f"Missing required vars (not set in .env): {', '.join(missing)}")


def deploy_mode() -> str:
    mode = os.environ.get("DEPLOY_MODE", "").lower()
    if mode not in _VALID_DEPLOY_MODES:
        die(f"DEPLOY_MODE must be set to 'standalone' or 'shared' in .env or .env.droplet (got: {mode!r})")
    return mode


def is_shared() -> bool:
    return deploy_mode() == "shared"


# ── Shared Docker network ───────────────────────────────────────────

def shared_network() -> str:
    """Return SHARED_NETWORK env var (trimmed); empty string if unset.

    The value is interpolated into remote ``docker network ...`` commands,
    so reject anything outside Docker's network-name grammar
    (``[a-zA-Z0-9][a-zA-Z0-9_.-]*``) here. This blocks shell metacharacters
    at the source rather than relying on every call site to quote.
    """
    val = os.environ.get("SHARED_NETWORK", "").strip()
    if val and not _DOCKER_NAME_RE.fullmatch(val):
        die(f"SHARED_NETWORK={val!r} is not a valid Docker network name "
            f"(must match [a-zA-Z0-9][a-zA-Z0-9_.-]*).")
    return val


def shared_network_compose_flag() -> str:
    """Return the ``-f docker-compose.shared-network.yml `` flag when
    SHARED_NETWORK is set (with trailing space), else empty string.

    The overlay marks the shared network as ``external: true`` so Compose
    does not try to own it. Without the overlay, Compose attempts to claim
    the network for the current project and warns if another project
    created it first.
    """
    return "-f docker-compose.shared-network.yml " if shared_network() else ""


def shared_network_compose_env() -> str:
    """Return ``SHARED_NETWORK='<value>' `` (trailing space) when set, else empty.

    Prepended to remote ``docker compose`` commands so Compose's variable
    interpolation always sees ``SHARED_NETWORK`` — even if the user placed it
    only in ``.env.droplet`` (which is CLI-only and not scp'd to the droplet).
    Shell-env precedence beats the droplet's ``.env``, so this also acts as a
    self-correcting nudge when the two files disagree.

    The value passes through ``shared_network()`` which validates it against
    Docker's name grammar, so direct interpolation is shell-safe; the single
    quotes match the surrounding style for ``COMPOSE_PROFILES`` etc.
    """
    net = shared_network()
    return f"SHARED_NETWORK='{net}' " if net else ""


def compose_invocation() -> tuple[str, str]:
    """Return ``(env_prefix, file_args)`` matching how deploy/sync invoke compose.

    ``env_prefix`` is the shell ``KEY='value' KEY2='value2' `` prefix.
    ``file_args`` is the ``-f docker-compose.yml [-f overlay.yml ...] `` string.
    The first file is always named: left out, Compose takes the files from a
    ``COMPOSE_FILE`` line of ``.env``.

    Mirrors the construction in ``deploy.py`` / ``sync.py`` so ``resume`` starts,
    and consumers that enumerate containers or tail logs after a deploy (e.g.
    ``sanity_check``) see, the same set of services as the deploy-time ``up``
    command — shared-mode profiles, shared-network overlay, and
    ``DEBUG_REPLICAS`` are all honoured.
    """
    cfg = config()
    overlays = ""
    if is_shared():
        overlays += "-f docker-compose.shared.yml "
    overlays += shared_network_compose_flag()
    file_args = f"-f docker-compose.yml {overlays}"

    profiles = cfg.compose_profiles()
    compose_env = cfg.compose_env()
    net_env = shared_network_compose_env()
    env_prefix = f"{compose_env}{net_env}COMPOSE_PROFILES='{profiles}' "
    return env_prefix, file_args


def ensure_shared_network(droplet_ip: str, strict_host_check: bool = True) -> None:
    """Idempotently create the SHARED_NETWORK on the droplet.

    No-op when SHARED_NETWORK is unset. Safe to run on every deploy/sync/resume —
    ``docker network inspect`` returns non-zero (network missing) → create;
    otherwise the create step is skipped.
    """
    net = shared_network()
    if not net:
        return
    print(f"Ensuring shared Docker network '{net}' exists on droplet...")
    ssh_cmd(
        droplet_ip,
        f"docker network inspect {net} >/dev/null 2>&1 || docker network create {net}",
        strict_host_check=strict_host_check,
    )


# ── SSH ─────────────────────────────────────────────────────────────

def ssh_key_path() -> str:
    return os.environ.get("SSH_KEY", str(Path.home() / ".ssh" / config().project_name))


def ssh_cmd(
    ip: str,
    command: str,
    strict_host_check: bool = True,
    capture: bool = False,
    timeout: float | None = None,
    accept_new_host_keys: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run ``ssh -i <key> root@<ip> <command>``.

    Knobs (orthogonal — each controls one concern):

    - ``strict_host_check=False`` adds ``StrictHostKeyChecking=no`` (used by
      new-droplet deploys where the host key isn't known yet and TOFU is
      acceptable).
    - ``timeout`` bounds the subprocess and adds ``BatchMode=yes`` +
      ``ConnectTimeout`` so a stalled connection or interactive prompt can't
      block the caller. Default is no timeout (interactive callers stay
      interactive).
    - ``accept_new_host_keys=True`` adds ``StrictHostKeyChecking=accept-new``,
      which auto-accepts UNKNOWN host keys on first connect but still rejects
      CHANGED keys (MITM protection intact). Use this for non-interactive
      callers that need to work on first contact (e.g. post-deploy sanity
      check). Mutually exclusive with ``strict_host_check=False`` — passing
      both is a caller bug and raises ``ValueError`` rather than silently
      letting ``=no`` win and downgrading host-key verification.
    """
    if accept_new_host_keys and not strict_host_check:
        raise ValueError(
            "ssh_cmd: accept_new_host_keys=True and strict_host_check=False "
            "are mutually exclusive — pick one host-key policy"
        )
    cmd = ["ssh", "-i", ssh_key_path()]
    # ConnectTimeout: caller-supplied timeout wins; else the 5s default for the
    # loose-host-check path; else SSH's default. Single source so the option is
    # never emitted twice.
    if timeout is not None:
        connect_timeout: int | None = max(1, min(int(timeout), 30))
    elif not strict_host_check:
        connect_timeout = 5
    else:
        connect_timeout = None
    # Host-key handling: three mutually exclusive modes.
    if not strict_host_check:
        cmd += ["-o", "StrictHostKeyChecking=no"]
    elif accept_new_host_keys:
        cmd += ["-o", "StrictHostKeyChecking=accept-new"]
    # else: SSH default (strict, prompts on unknown — fine for interactive use).
    if connect_timeout is not None:
        cmd += ["-o", f"ConnectTimeout={connect_timeout}"]
    if timeout is not None:
        # BatchMode=yes makes SSH fail fast on any prompt (auth, host-key)
        # rather than hanging on stdin. Only enabled when timeout is set, so
        # interactive `make ssh` users still get prompted normally.
        cmd += ["-o", "BatchMode=yes"]
    cmd += [f"root@{ip}", command]
    if capture:
        return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=timeout)
    return subprocess.run(cmd, check=True, text=True, timeout=timeout)


def scp_file(
    local_path: str | Path,
    remote_path: str,
    ip: str,
    strict_host_check: bool = True,
) -> subprocess.CompletedProcess[str]:
    cmd = ["scp", "-i", ssh_key_path()]
    if not strict_host_check:
        cmd += ["-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=5"]
    cmd += [str(local_path), f"root@{ip}:{remote_path}"]
    return subprocess.run(cmd, check=True, text=True)


# ── DigitalOcean API ────────────────────────────────────────────────

def do_api(method: str, path: str, data: dict[str, object] | None = None) -> dict[str, Any]:
    token = env("DO_API_TOKEN")
    url = f"https://api.digitalocean.com/v2{path}"
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            content = resp.read()
            return json.loads(content) if content else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode()
        die(f"DO API error ({e.code} {method} {path}): {err_body}")


# ── Terraform ───────────────────────────────────────────────────────

def terraform(
    *args: str,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = ["terraform", *args]
    cwd = str(config().project_dir / "terraform")
    if capture:
        return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True)
    return subprocess.run(cmd, cwd=cwd, check=True, text=True)
