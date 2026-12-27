"""Code that escaped the engine and Node cannot reach another run or the supervisor.

Every run has a system user of its own. The requests of other users' runs are
in the memory of those two processes, in their pipes and on the socket.
"""

import json
import subprocess
import time
from typing import Any

import pytest

from user_code_sandbox.tests.e2e.conftest import UserCodeSandbox

_SOCKET_PATH = "/run/relayport-user-code-sandbox/sandbox.sock"
_ENDLESS = "while (true);"


def _user_of(process: dict[str, Any]) -> str:
    return str(process["status"]["Uid"].split()[0])


def _try_to_reach(sandbox: UserCodeSandbox, pid: int, *, user: str) -> dict[str, str]:
    """What *user* may do to a process: "allowed", or the error Linux gives."""
    results: dict[str, str] = json.loads(sandbox.node(f"""
        const attempts = {{
          "read its memory": () => fs.closeSync(fs.openSync("/proc/{pid}/mem", "r")),
          "change its memory": () => fs.closeSync(fs.openSync("/proc/{pid}/mem", "r+")),
          "read its environment": () => fs.readFileSync("/proc/{pid}/environ"),
          "list its files": () => fs.readdirSync("/proc/{pid}/fd"),
          "stop it": () => process.kill({pid}, 0),
        }};
        const results = {{}};
        for (const [name, attempt] of Object.entries(attempts)) {{
          try {{ attempt(); results[name] = "allowed" }} catch (error) {{ results[name] = error.code }}
        }}
        console.log(JSON.stringify(results));
    """, user=f"{user}:{user}"))
    return results


def test_every_run_has_a_user_of_its_own(sandbox: UserCodeSandbox) -> None:
    users = [_user_of(sandbox.describe_processes()["run"]) for _ in range(2)]
    assert len(set(users)) == 2


def test_run_cannot_reach_another_run_or_the_supervisor(sandbox: UserCodeSandbox) -> None:
    endless = sandbox.start(_ENDLESS, trades=20)
    processes = sandbox.look_at_processes()
    run, supervisor = processes["run"], processes["supervisor"]
    other_user = str(int(_user_of(run)) + 1)
    from_other_run = _try_to_reach(sandbox, run["pid"], user=other_user)
    to_supervisor = _try_to_reach(sandbox, supervisor["pid"], user=_user_of(run))
    # The same attempts work on a process of the same user: they would find a gap.
    # Its memory is left out: Ubuntu also refuses that between two processes of
    # one user (kernel.yama.ptrace_scope), Docker on a Mac does not.
    from_same_user = _try_to_reach(sandbox, run["pid"], user=_user_of(run))
    endless.result(timeout=20)
    for attempt in ("read its environment", "list its files", "stop it"):
        assert from_same_user[attempt] == "allowed", from_same_user
    assert set(from_other_run.values()) <= {"EACCES", "EPERM"}, from_other_run
    assert set(to_supervisor.values()) <= {"EACCES", "EPERM"}, to_supervisor


@pytest.mark.parametrize("attempt", [
    f'net.connect("{_SOCKET_PATH}").on("connect", () => console.log("allowed"))'
    '.on("error", (error) => console.log(error.code))',
    f'try {{ fs.unlinkSync("{_SOCKET_PATH}"); console.log("allowed") }}'
    " catch (error) { console.log(error.code) }",
], ids=["send a request", "replace the socket"])
def test_run_cannot_use_the_socket(sandbox: UserCodeSandbox, attempt: str) -> None:
    assert sandbox.node(attempt) == "EACCES"


@pytest.mark.parametrize("user", [0, 20_000])
def test_run_cannot_become_another_user(sandbox: UserCodeSandbox, user: int) -> None:
    code = sandbox.node(f"""
        try {{ process.setuid({user}); console.log("allowed") }}
        catch (error) {{ console.log(error.code) }}
    """)
    assert code == "EPERM"


def test_nothing_of_a_run_outlives_it(sandbox: UserCodeSandbox) -> None:
    endless = sandbox.start(_ENDLESS, trades=15)
    user = _user_of(sandbox.look_at_processes()["run"])
    count_processes = f"""
        const isOfUser = (pid) => {{
          try {{ return /^Uid:\\t{user}\\t/m.test(fs.readFileSync(`/proc/${{pid}}/status`, "utf8")) }}
          catch {{ return false }}
        }};
        console.log(fs.readdirSync("/proc").filter((name) => /^\\d+$/.test(name)).filter(isOfUser).length);
    """
    # In a session of its own: killing the group of the run does not reach it.
    subprocess.run(
        ["docker", "exec", "-u", f"{user}:{user}", sandbox.container_id,
         "sh", "-c", "setsid sleep 60 > /dev/null 2>&1 &"],
        check=True, capture_output=True, timeout=20,
    )
    assert int(sandbox.node(count_processes)) == 2
    endless.result(timeout=20)
    time.sleep(0.1)
    # Not even the entry of an ended process, which counts towards the limit.
    assert sandbox.node(count_processes) == "0"
