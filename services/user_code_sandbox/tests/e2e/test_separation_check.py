"""The supervisor refuses to start on a machine that does not keep the runs apart.

Each test starts a second container of the same image, with settings that take
one thing away that the separation needs.
"""

import subprocess
import time
from collections.abc import Iterator

import pytest

from user_code_sandbox.tests.e2e.conftest import UserCodeSandbox

_CONTAINER = "relayport-test-separation-check"
_SOCKET_DIR = "/run/relayport-user-code-sandbox"
_CAPABILITIES = ("SETUID", "SETGID", "KILL")
# As in docker-compose.yml: none of the kernel's objects that outlive their run.
_SYSCTLS = {
    "kernel.shmmni": "0",
    "kernel.msgmni": "0",
    "kernel.sem": "0 0 0 0",
    "fs.mqueue.queues_max": "0",
}


@pytest.fixture(autouse=True)
def _remove_container() -> Iterator[None]:
    yield
    subprocess.run(["docker", "rm", "-f", _CONTAINER], capture_output=True, timeout=30)


def _start(
    sandbox: UserCodeSandbox, *, directory_mode: str = "0700",
    capabilities: tuple[str, ...] = _CAPABILITIES,
    sysctls: dict[str, str] = _SYSCTLS,
) -> tuple[int | None, str]:
    """The exit code, or None when it waits for runs, and the log."""
    description = sandbox.inspect()
    [source] = [
        mount["Source"] for mount in description["Mounts"] if mount["Destination"] == "/app/src"
    ]
    subprocess.run(
        ["docker", "run", "-d", "--name", _CONTAINER, "--init", "--read-only",
         "--network", "none", "--cap-drop", "ALL",
         *(f"--cap-add={capability}" for capability in capabilities),
         "--security-opt", "no-new-privileges:true",
         *(f"--sysctl={name}={value}" for name, value in sysctls.items()),
         "--tmpfs", f"{_SOCKET_DIR}:mode={directory_mode}", "-v", f"{source}:/app/src:ro",
         description["Config"]["Image"]],
        check=True, capture_output=True, timeout=30,
    )
    log = ""
    ends_at = time.monotonic() + 25
    while time.monotonic() < ends_at:
        state = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}} {{.State.ExitCode}}", _CONTAINER],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout.split()
        logs = subprocess.run(
            ["docker", "logs", _CONTAINER], check=True, capture_output=True, text=True, timeout=30,
        )
        log = logs.stdout + logs.stderr
        if state[0] == "false":
            return int(state[1]), log
        if "Waiting for runs" in log:
            return None, log
        time.sleep(0.2)
    pytest.fail(f"Neither started nor stopped: {log}")


def test_starts_when_the_runs_are_kept_apart(sandbox: UserCodeSandbox) -> None:
    exit_code, log = _start(sandbox)
    assert exit_code is None, log


def test_refuses_to_start_when_a_run_can_reach_the_socket(sandbox: UserCodeSandbox) -> None:
    exit_code, log = _start(sandbox, directory_mode="0777")
    assert exit_code == 1
    assert "A run was not refused to write to the socket's directory: allowed" in log
    assert "Refusing to start" in log


@pytest.mark.parametrize("missing", _CAPABILITIES)
def test_refuses_to_start_without_a_capability_it_needs(
    sandbox: UserCodeSandbox, missing: str,
) -> None:
    others = tuple(capability for capability in _CAPABILITIES if capability != missing)
    exit_code, log = _start(sandbox, capabilities=others)
    assert exit_code == 1, log
    assert "Waiting for runs" not in log


@pytest.mark.parametrize(("missing", "left_behind"), [
    ("kernel.shmmni", "System V shared memory"),
    ("kernel.msgmni", "System V message queues"),
    ("kernel.sem", "System V semaphores"),
    ("fs.mqueue.queues_max", "POSIX message queues"),
])
def test_refuses_to_start_when_a_run_can_leave_something_in_the_kernel(
    sandbox: UserCodeSandbox, missing: str, left_behind: str,
) -> None:
    others = {name: value for name, value in _SYSCTLS.items() if name != missing}
    exit_code, log = _start(sandbox, sysctls=others)
    assert exit_code == 1, log
    assert f"A run can leave {left_behind} behind" in log
    assert "Waiting for runs" not in log
