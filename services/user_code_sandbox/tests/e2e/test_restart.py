"""The container is started again while the relay still holds the socket's volume."""

import subprocess
import time

import pytest

from user_code_sandbox.tests.e2e.conftest import UserCodeSandbox


@pytest.fixture(autouse=True)
def _container_survives() -> None:
    """Replaces the check of conftest.py: this test stops the container itself."""


def test_works_after_a_restart(sandbox: UserCodeSandbox) -> None:
    assert sandbox.client_shell("test -S /run/relayport-user-code-sandbox/sandbox.sock").returncode == 0
    # Killed at once, so that it cannot remove its socket.
    subprocess.run(
        ["docker", "restart", "-t", "0", sandbox.container_id], check=True, capture_output=True,
    )
    ends_at = time.monotonic() + 10
    while "raised" in (reply := sandbox.run("return [$context.trade.symbol]")) and time.monotonic() < ends_at:
        time.sleep(0.25)
    assert reply.get("results") == [{"cells": ["AAPL"]}], reply
