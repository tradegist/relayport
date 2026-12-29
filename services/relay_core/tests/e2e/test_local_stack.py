"""Where a made-up fill goes while DEBUG_WEBHOOK_PATH is not set, per stack.

The test stack itself sets that variable, so these tests start the relay's
image once more, on the stack's network, with a data directory of its own. The
debug inbox stands in for the real destination of a notifier: the relay only
knows it as the URL that the notifier was given.
"""

import subprocess
import time
import uuid
from collections.abc import Iterator

import httpx
import pytest

from relay_core.tests.e2e.conftest import (
    _REPO_DIR,
    API_TOKEN,
    CONSOLE_PASSWORD,
    DEBUG_INBOX_PATH,
    run_compose,
)

_IMAGE_COMMAND = ("python", "-u", "-m", "relay_core.main")
_NETWORK = "relayport-test"
# What someone might put in .env.relays to get the local behaviour.
_LOOK_ALIKE_VARIABLES = {"LOCAL_STACK": "true", "IS_LOCAL_STACK": "true", "CLI_ENV": "local"}
_START_TIMEOUT_S = 30


def _docker(*args: str) -> str:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr[-2000:]
    return (result.stdout + result.stderr).strip()


class RelayContainer:
    """One more relay, without DEBUG_WEBHOOK_PATH."""

    def __init__(self, *arguments: str, **env: str) -> None:
        self.name = f"relayport-test-made-up-fills-{uuid.uuid4().hex[:8]}"
        variables = {
            "API_TOKEN": API_TOKEN,
            "RELAYS": "",
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": f"http://debug:9000{DEBUG_INBOX_PATH}",
            "WEBHOOK_SECRET": "test-webhook-secret",
            "WEB_CONSOLE_ENABLED": "true",
            "CONSOLE_PASSWORD": CONSOLE_PASSWORD,
            "FX_RATES_ENABLED": "false",
            **_LOOK_ALIKE_VARIABLES,
            **env,
        }
        image = _docker("inspect", "-f", "{{.Image}}", run_compose("ps", "-q", "relays"))
        _docker(
            "run", "-d", "--name", self.name, "--network", _NETWORK,
            "-p", "127.0.0.1:0:8000",
            *(f"--tmpfs=/data/{directory}" for directory in ("dedup", "meta", "logs", "config")),
            *(
                f"-v={_REPO_DIR}/services/{package}:/app/{package}:ro"
                for package in ("relay_core", "relays", "integrations", "shared")
            ),
            f"-v={_REPO_DIR}/.secrets.test/:/run/relayport-secrets:ro",
            *(f"-e={name}={value}" for name, value in variables.items()),
            image, *_IMAGE_COMMAND, *arguments,
        )

    def is_running(self) -> bool:
        return _docker("inspect", "-f", "{{.State.Running}}", self.name) == "true"

    def logs(self) -> str:
        return _docker("logs", self.name)

    def wait_until_it_answers(self) -> str:
        """Return the address of its API."""
        ends_at = time.monotonic() + _START_TIMEOUT_S
        last_error: httpx.HTTPError | None = None
        while time.monotonic() < ends_at and self.is_running():
            url = f"http://{_docker('port', self.name, '8000/tcp').splitlines()[0]}"
            try:
                if httpx.get(f"{url}/health", timeout=2.0).status_code == 200:
                    return url
            except httpx.HTTPError as error:
                last_error = error  # Not listening yet: try again.
            time.sleep(0.5)
        pytest.fail(f"The relay did not start (last error: {last_error!r}): {self.logs()[-2000:]}")

    def wait_until_it_ends(self) -> int:
        """Return its exit code."""
        ends_at = time.monotonic() + _START_TIMEOUT_S
        while time.monotonic() < ends_at:
            if not self.is_running():
                return int(_docker("inspect", "-f", "{{.State.ExitCode}}", self.name))
            time.sleep(0.5)
        pytest.fail("The relay still runs")

    def remove(self) -> None:
        subprocess.run(["docker", "rm", "-f", "-v", self.name], capture_output=True, timeout=60)


@pytest.fixture
def containers() -> Iterator[list[RelayContainer]]:
    """The containers a test adds to the list are removed after it."""
    started: list[RelayContainer] = []
    yield started
    for container in started:
        container.remove()


def _send_fake_fill(url: str) -> httpx.Response:
    return httpx.post(
        f"{url}/relays/ibkr/fake-fill", json={"side": "buy", "symbol": "LOCALFAKE"},
        headers={"Authorization": f"Bearer {API_TOKEN}"}, timeout=15.0,
    )


def _count_trades_in_inbox(inbox_api: httpx.Client) -> int:
    payloads = inbox_api.get(DEBUG_INBOX_PATH).json()["payloads"]
    return sum(
        trade["symbol"] == "LOCALFAKE"
        for entry in payloads for trade in entry["payload"].get("data", [])
    )


def test_local_stack_sends_a_made_up_fill_to_the_notifiers_own_url(
    inbox_api: httpx.Client, containers: list[RelayContainer],
) -> None:
    inbox_api.delete(DEBUG_INBOX_PATH)
    containers.append(RelayContainer("--local-stack", FAKE_FILL_RELAYS="ibkr"))
    resp = _send_fake_fill(containers[0].wait_until_it_answers())
    assert resp.status_code == 200, resp.text
    assert _count_trades_in_inbox(inbox_api) == 1
    assert "own destinations (local stack)" in containers[0].logs()


def test_other_stack_has_no_fake_fill_route(
    inbox_api: httpx.Client, containers: list[RelayContainer],
) -> None:
    inbox_api.delete(DEBUG_INBOX_PATH)
    containers.append(RelayContainer())
    resp = _send_fake_fill(containers[0].wait_until_it_answers())
    assert resp.status_code == 404
    # aiohttp's own page: with the route, an unknown relay is answered in JSON.
    assert "application/json" not in resp.headers["Content-Type"]
    assert _count_trades_in_inbox(inbox_api) == 0


def test_other_stack_refuses_to_start_with_a_relay_for_fake_fills(
    containers: list[RelayContainer],
) -> None:
    containers.append(RelayContainer(FAKE_FILL_RELAYS="ibkr"))
    assert containers[0].wait_until_it_ends() != 0
    assert "this is not the local stack" in containers[0].logs()
