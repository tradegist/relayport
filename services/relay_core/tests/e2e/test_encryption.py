"""Encryption E2E — what the relay really stores, seen from inside its container.

The API never returns a secret, so it cannot show how one is stored: these
tests read the database files and run a command in the ``relays`` container.
"""

import json
import secrets
import shlex
import subprocess
from pathlib import Path

import httpx

from relay_core.tests.e2e.conftest import CONSOLE_API, E2E_COMPOSE

_REPO_DIR = Path(__file__).resolve().parents[4]

# Prints which of its arguments are readable in a file of the config volume:
# the databases, their write-ahead files and anything else left there.
_FIND_READABLE_TEXTS = """
import json, pathlib, sys
contents = [f.read_bytes() for f in pathlib.Path("/data/config").rglob("*") if f.is_file()]
print(json.dumps([t for t in sys.argv[1:] if any(t.encode() in c for c in contents)]))
"""


def _run_in_relays(*command: str) -> str:
    """Run *command* in the relays container and return what it printed."""
    result = subprocess.run(
        [*shlex.split(E2E_COMPOSE), "exec", "-T", "relays", *command],
        cwd=_REPO_DIR, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip()


def test_notifier_secrets_are_not_readable_in_the_database_files(
    console_api: httpx.Client,
) -> None:
    # New values on every run: the volume outlives it.
    run_id = secrets.token_hex(8)
    name = f"e2e encryption {run_id}"
    signing_secret = f"e2e-signing-secret-{run_id}"
    header_value = f"e2e-header-value-{run_id}"
    url_path = f"e2e-url-path-{run_id}"

    created = console_api.post(f"{CONSOLE_API}/notifiers", json={
        "type": "webhook",
        "name": name,
        # Never sent to: the test only looks at how it is stored.
        "enabled": False,
        "relays": ["ibkr"],
        "settings": {"url": f"http://debug:9000/{url_path}", "headerName": "X-E2E"},
        "secrets": {"secret": signing_secret, "headerValue": header_value},
    })
    assert created.status_code == 201, created.text
    try:
        readable = json.loads(_run_in_relays(
            "python", "-c", _FIND_READABLE_TEXTS,
            name, signing_secret, header_value, url_path,
        ))
    finally:
        console_api.delete(f"{CONSOLE_API}/notifiers/{created.json()['id']}")

    # The name is stored readable. Finding it proves that the search looks at
    # the file that holds this notifier.
    assert readable == [name]


def test_previous_key_check_runs_in_the_container() -> None:
    """``make encryption-key FINISH=1`` deletes the previous key on this answer."""
    assert _run_in_relays("python", "-m", "relay_core.previous_key_check") == "unused"
