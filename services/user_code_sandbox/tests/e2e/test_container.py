"""What the container allows, for code that would escape both the engine and Node.

Each test covers one restriction of the ``user_code_sandbox`` service in
docker-compose.yml.
"""

import json
from typing import Any

import pytest

from user_code_sandbox.tests.e2e.conftest import UserCodeSandbox

_SOCKET_DIR = "/run/relayport-user-code-sandbox"
_NO_CAPABILITIES = "0000000000000000"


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


@pytest.mark.parametrize("name", ["supervisor", "run"])
class TestProcess:
    def test_is_not_root(self, processes: dict[str, Any], name: str) -> None:
        status = processes[name]["status"]
        assert status["Uid"].split() == ["1000"] * 4
        assert status["Gid"].split() == ["1000"] * 4

    def test_has_no_capability(self, processes: dict[str, Any], name: str) -> None:
        status = processes[name]["status"]
        for capability_set in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
            assert status[capability_set] == _NO_CAPABILITIES, capability_set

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


def test_only_the_socket_directory_is_writable(sandbox: UserCodeSandbox) -> None:
    writable = json.loads(sandbox.node("""
        const mounts = fs.readFileSync("/proc/mounts", "utf8").trim().split("\\n").map((l) => l.split(" ")[1]);
        const usual = ["/", "/app", "/app/src", "/tmp", "/var/tmp", "/home/node", "/run", "/dev/shm", "/dev/mqueue"];
        const isWritable = (directory) => {
          const file = path.join(directory, "left-behind");
          try { fs.writeFileSync(file, "x"); fs.unlinkSync(file); return true } catch { return false }
        };
        console.log(JSON.stringify([...new Set([...mounts, ...usual])].filter(isWritable)));
    """))
    assert writable == [_SOCKET_DIR]


def test_socket_directory_is_small(sandbox: UserCodeSandbox) -> None:
    written = json.loads(sandbox.node(f"""
        const file = "{_SOCKET_DIR}/left-behind";
        const descriptor = fs.openSync(file, "w");
        let bytes = 0, code = null;
        try {{ while (bytes < 1e7) bytes += fs.writeSync(descriptor, Buffer.alloc(4096)) }}
        catch (error) {{ code = error.code }}
        fs.unlinkSync(file);
        console.log(JSON.stringify([bytes, code]));
    """))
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
