"""What the container allows, for code that would escape both the engine and Node.

Each test covers one restriction of the ``user_code_sandbox`` service in
docker-compose.yml.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from user_code_sandbox.tests.e2e.conftest import UserCodeSandbox

_SOCKET_DIR = "/run/relayport-user-code-sandbox"
_NO_CAPABILITIES = "0000000000000000"
# CAP_KILL, CAP_SETGID and CAP_SETUID, by their numbers in Linux.
_SUPERVISOR_CAPABILITIES = 1 << 5 | 1 << 6 | 1 << 7
_SUPERVISOR_USER = "0:0"


def _cgroup(sandbox: UserCodeSandbox, name: str) -> str:
    return sandbox.node(f"console.log(fs.readFileSync('/sys/fs/cgroup/{name}', 'utf8').trim())")


def test_no_network(sandbox: UserCodeSandbox) -> None:
    interfaces = sandbox.node("""
        console.log(Object.values(os.networkInterfaces()).flat().filter((i) => !i.internal).length)
    """)
    assert interfaces == "0"
    # An address reserved for documentation, and the relay's name in the stack.
    codes = sandbox.node("""
        for (const host of ["192.0.2.1", "relays"]) {
          net.connect({ host, port: 8000, timeout: 3000 })
            .on("error", (error) => console.log(error.code))
            .on("timeout", function () { console.log("no refusal"); this.destroy() })
            .on("connect", function () { console.log("connected"); this.destroy() })
        }
    """)
    assert set(codes.split()) <= {"ENETUNREACH", "EAI_AGAIN", "ENOTFOUND"}, codes


_NETWORK_USES = {
    "connect": 'net.connect(9, "127.0.0.1").on("connect", allowed).on("error", refused)',
    "listen": 'net.createServer().on("error", refused).listen(0, "127.0.0.1", allowed)',
    "send a datagram": (
        'dgram.createSocket("udp4").on("error", refused)'
        '.send("x", 9, "127.0.0.1", (error) => (error ? refused(error) : allowed()))'
    ),
    "look a name up": 'dns.lookup("localhost", (error) => (error ? refused(error) : allowed()))',
}


@pytest.mark.parametrize("use", list(_NETWORK_USES.values()), ids=list(_NETWORK_USES))
def test_node_refuses_the_network_to_a_run(
    sandbox: UserCodeSandbox, processes: dict[str, Any], use: str,
) -> None:
    """Code that escaped the engine, and not Node, cannot use the loopback interface either."""
    # The options that the process of a run really has: between Node and its file.
    node_options = processes["run"]["command"][1:-1]
    assert "--permission" in node_options, node_options
    script = f"""
        const allowed = () => {{ console.log("allowed"); process.exit() }};
        const refused = (error) => {{ console.log(error.code); process.exit() }};
        process.on("uncaughtException", refused);
        {use};
    """
    assert sandbox.node(script, node_options=node_options) == "ERR_ACCESS_DENIED"
    # The same use is not refused without the options: it is they that refuse.
    assert sandbox.node(script) != "ERR_ACCESS_DENIED"


def test_run_is_not_root(processes: dict[str, Any]) -> None:
    status = processes["run"]["status"]
    [user] = set(status["Uid"].split())
    assert 20_000 <= int(user) <= 59_999
    assert status["Gid"].split() == [user] * 4
    assert status["Groups"] == ""


def test_run_has_no_capability(processes: dict[str, Any]) -> None:
    for capability_set in ("CapInh", "CapPrm", "CapEff", "CapAmb"):
        assert processes["run"]["status"][capability_set] == _NO_CAPABILITIES, capability_set


def test_supervisor_has_three_capabilities(processes: dict[str, Any]) -> None:
    for capability_set in ("CapPrm", "CapEff", "CapBnd"):
        assert int(processes["supervisor"]["status"][capability_set], 16) == _SUPERVISOR_CAPABILITIES


@pytest.mark.parametrize("name", ["supervisor", "run"])
class TestProcess:
    def test_cannot_gain_privileges(self, processes: dict[str, Any], name: str) -> None:
        assert processes[name]["status"]["NoNewPrivs"] == "1"

    def test_system_calls_are_filtered(self, processes: dict[str, Any], name: str) -> None:
        assert processes[name]["status"]["Seccomp"] == "2"


def test_run_has_an_empty_environment(processes: dict[str, Any]) -> None:
    assert processes["run"]["environment"] == ["TZ=UTC"]


def test_container_holds_no_secret(sandbox: UserCodeSandbox, processes: dict[str, Any]) -> None:
    names = {variable.partition("=")[0] for variable in processes["supervisor"]["environment"]}
    assert names <= {"PATH", "HOSTNAME", "HOME", "PWD", "NODE_VERSION", "YARN_VERSION"}
    mounts = {mount["Destination"] for mount in sandbox.inspect()["Mounts"]}
    # The source is mounted in the test and local stacks only.
    assert mounts == {_SOCKET_DIR, "/app/src"}
    files = json.loads(sandbox.node("console.log(JSON.stringify(fs.readdirSync('/app').sort()))"))
    assert files == ["node_modules", "package.json", "src"]


@pytest.mark.parametrize(("user", "expected"), [
    # /dev is in memory too, and belongs to root.
    ("59999:59999", []), (_SUPERVISOR_USER, ["/dev", _SOCKET_DIR]),
], ids=["run", "supervisor"])
def test_a_run_can_write_nowhere_and_the_supervisor_only_in_memory(
    sandbox: UserCodeSandbox, user: str, expected: list[str],
) -> None:
    writable = json.loads(sandbox.node("""
        const mounts = fs.readFileSync("/proc/mounts", "utf8").trim().split("\\n").map((l) => l.split(" ")[1]);
        const usual = ["/", "/app", "/app/src", "/tmp", "/var/tmp", "/home/node", "/run", "/dev/shm", "/dev/mqueue"];
        // Creating a file is what counts: in /dev/mqueue a file is a message queue, which
        // cannot be written to as a file and stays there all the same.
        const isWritable = (directory) => {
          const file = path.join(directory, "left-behind");
          try { fs.closeSync(fs.openSync(file, "wx")); fs.unlinkSync(file); return true } catch { return false }
        };
        console.log(JSON.stringify([...new Set([...mounts, ...usual])].filter(isWritable)));
    """, user=user))
    assert writable == expected


# IPC_PRIVATE is 0 and IPC_CREAT 01000: a new object of its own, open to every user.
_LEFT_IN_THE_KERNEL = {
    "System V shared memory": "shmget(0, 4096, 01000 | 0666)",
    "System V message queue": "msgget(0, 01000 | 0666)",
    "System V semaphores": "semget(0, 1, 01000 | 0666)",
}


@pytest.mark.parametrize("name", _LEFT_IN_THE_KERNEL)
def test_a_run_can_leave_nothing_in_the_kernel_for_the_next_one(
    sandbox: UserCodeSandbox, name: str,
) -> None:
    """Such an object belongs to no process: nothing would end it with its run."""
    perl = f'print defined({_LEFT_IN_THE_KERNEL[name]}) ? "allowed" : "refused"'
    answer = sandbox.node(f"""
        console.log(child_process.execFileSync("perl", ["-e", {json.dumps(perl)}]).toString());
    """)
    assert answer == "refused"


def test_a_run_can_leave_no_message_queue_in_the_kernel(sandbox: UserCodeSandbox) -> None:
    answer = sandbox.node("""
        const file = "/dev/mqueue/left-behind";
        try { fs.closeSync(fs.openSync(file, "wx")); fs.unlinkSync(file); console.log("allowed") }
        catch (error) { console.log(error.code) }
    """)
    assert answer == "ENOSPC"


def test_node_has_the_fix_that_a_run_needs(sandbox: UserCodeSandbox) -> None:
    """The supervisor refuses to start on an older one: the image must not be built with it."""
    limits = (Path(__file__).resolve().parents[2] / "src" / "limits.ts").read_text()
    [needed] = re.findall(r'export const MIN_NODE_VERSION = "(\d+)\.(\d+)\.(\d+)";', limits)
    running = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", sandbox.node("console.log(process.version)"))
    assert running is not None
    assert tuple(map(int, running.groups())) >= tuple(map(int, needed))


def test_socket_directory_is_small(sandbox: UserCodeSandbox) -> None:
    written = json.loads(sandbox.node(f"""
        const file = "{_SOCKET_DIR}/left-behind";
        const descriptor = fs.openSync(file, "w");
        let bytes = 0, code = null;
        try {{ while (bytes < 1e7) bytes += fs.writeSync(descriptor, Buffer.alloc(4096)) }}
        catch (error) {{ code = error.code }}
        fs.unlinkSync(file);
        console.log(JSON.stringify([bytes, code]));
    """, user=_SUPERVISOR_USER))
    assert written == [64 * 1024, "ENOSPC"]


def test_relay_cannot_write_to_the_socket_directory(sandbox: UserCodeSandbox) -> None:
    result = sandbox.client_shell(f"touch {_SOCKET_DIR}/x")
    assert result.returncode != 0
    assert "Read-only file system" in result.stderr


def test_memory_is_limited(sandbox: UserCodeSandbox) -> None:
    assert int(_cgroup(sandbox, "memory.max")) == 128 * 1024 * 1024
    assert _cgroup(sandbox, "memory.swap.max") == "0"
    allocated_mb = sandbox.node("""
        fs.writeFileSync("/proc/self/oom_score_adj", "1000");
        const kept = [];
        while (kept.length < 40) { kept.push(Buffer.alloc(10485760, 1)); fs.writeSync(1, kept.length * 10 + "\\n") }
    """, check=False).split()
    assert 0 < int(allocated_mb[-1]) <= 128


def test_run_is_the_first_to_be_killed_when_memory_runs_out(processes: dict[str, Any]) -> None:
    assert processes["run"]["oomScoreAdj"] == 1000
    assert processes["supervisor"]["oomScoreAdj"] == 0


def test_cpu_is_limited(sandbox: UserCodeSandbox) -> None:
    quota, period = _cgroup(sandbox, "cpu.max").split()
    assert int(quota) / int(period) == 0.5


def test_number_of_processes_is_limited(sandbox: UserCodeSandbox) -> None:
    started = int(sandbox.node("""
        const children = [];
        for (let n = 0; n < 200; n++) {
          const child = child_process.spawn("sleep", ["20"], { stdio: "ignore" });
          child.on("error", () => {});
          if (child.pid) children.push(child);
        }
        console.log(children.length);
        for (const child of children) child.kill("SIGKILL");
    """))
    assert 0 < started < 64
