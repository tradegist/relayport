"""Fixtures of the attack tests: the relay's real client against the real container.

The container must be up: ``make user-code-sandbox-attack`` or ``make e2e-up``.
"""

import itertools
import json
import shlex
import subprocess
import threading
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import pytest

from relay_core.tests.e2e.conftest import E2E_COMPOSE

_REPO_DIR = Path(__file__).resolve().parents[4]
_CLIENT_CONTAINER = "relayport-test-sandbox-client"

# Runs in a container of the `relays` image: a Unix socket on a Docker volume
# cannot be reached from the host. One process answers every test, each request
# (a line of JSON) in a thread, as the relay does.
_CLIENT_SCRIPT = """
import dataclasses, json, sys, threading, time
from relay_core.user_code_sandbox.client import UserCodeInput, run_user_code
from relay_core.relay_id import RelayId
from shared import Trade

def make_input(n, raw_fields):
    trade = Trade(
        orderId=str(n), symbol="AAPL", assetClass="equity", side="sell", price=10, volume=3,
        cost=30, fee=1, fillCount=1, execIds=[f"e{n}"], timestamp="2026-01-02T03:04:05Z",
        source="flex", raw={"n": n, **{f"k{i}": i for i in range(raw_fields)}},
    )
    return UserCodeInput(trade=trade, broker="ibkr", relay_id=RelayId("ibkr"))

def handle(request):
    started_at = time.monotonic()
    try:
        results = run_user_code(
            request["code"],
            [make_input(n, request["raw_fields"]) for n in range(request["trades"])],
            kind=request["kind"], deadline_s=request["deadline_s"],
        )
        reply = {"results": [dataclasses.asdict(result) for result in results]}
    except Exception as exc:
        reply = {"raised": type(exc).__name__, "message": str(exc)}
    times = {"started_at": started_at, "ended_at": time.monotonic()}
    sys.stdout.write(json.dumps({"id": request["id"], **reply, **times}) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    threading.Thread(target=handle, args=(json.loads(line),)).start()
"""

# A user of the range the runs have, which none of them gets during the tests.
_ESCAPED_CODE_USER = "59999:59999"

# The supervisor and the process of a run, as the kernel describes them. Waits
# for a run to be there.
_DESCRIBE_PROCESSES = """
const fs = require("node:fs");
const read = (pid, file) => fs.readFileSync(`/proc/${pid}/${file}`, "utf8");
const describe = (pid) => ({
  pid: Number(pid),
  command: read(pid, "cmdline").split("\\0").filter(Boolean),
  status: Object.fromEntries(read(pid, "status").trim().split("\\n").map((l) => l.split(/:\\s*/))),
  environment: read(pid, "environ").split("\\0").filter(Boolean),
  oomScoreAdj: Number(read(pid, "oom_score_adj")),
});
const find = (file) => fs.readdirSync("/proc").filter((name) => /^\\d+$/.test(name)).find((pid) => {
  try {
    const command = read(pid, "cmdline").split("\\0");
    return command[0].endsWith("node") && command.at(-2).endsWith(file);
  } catch { return false }
});
const endsAt = Date.now() + 5000;
const timer = setInterval(() => {
  const run = find("src/run.ts");
  if (!run && Date.now() < endsAt) return;
  clearInterval(timer);
  console.log(JSON.stringify({ supervisor: describe(find("src/supervisor.ts")), run: describe(run) }));
}, 10);
"""


def _docker(*args: str, input_text: str | None = None, check: bool = True) -> str:
    result = subprocess.run(
        ["docker", *args], input=input_text, capture_output=True, text=True, timeout=60,
    )
    if check:
        assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout


def _compose(*args: str) -> str:
    result = subprocess.run(
        [*shlex.split(E2E_COMPOSE), *args], cwd=_REPO_DIR, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip()


class UserCodeSandbox:
    """The container under test, and the relay's client that talks to it."""

    def __init__(self, container_id: str, client: subprocess.Popen[str]) -> None:
        self.container_id = container_id
        self._client = client
        self._next_id = itertools.count()
        self._replies: dict[int, Future[dict[str, Any]]] = {}
        threading.Thread(target=self._read_replies, daemon=True).start()

    def _read_replies(self) -> None:
        for line in self._client.stdout or ():
            reply = json.loads(line)
            self._replies.pop(reply["id"]).set_result(reply)

    def start(
        self, code: str, *, trades: int = 1, kind: str = "preview", deadline_s: float = 25,
        raw_fields: int = 0,
    ) -> Future[dict[str, Any]]:
        """Send *code* through the relay's client; its results, or what it raised, come later."""
        request_id = next(self._next_id)
        request = {
            "id": request_id,
            "code": code, "trades": trades, "kind": kind, "deadline_s": deadline_s,
            "raw_fields": raw_fields,
        }
        reply: Future[dict[str, Any]] = Future()
        self._replies[request_id] = reply
        if self._client.stdin is None:
            raise RuntimeError("The client was started without a stdin")
        self._client.stdin.write(json.dumps(request) + "\n")
        self._client.stdin.flush()
        return reply

    def run(
        self, code: str, *, trades: int = 1, kind: str = "preview", deadline_s: float = 25,
    ) -> dict[str, Any]:
        reply = self.start(code, trades=trades, kind=kind, deadline_s=deadline_s)
        return reply.result(timeout=deadline_s + 10)

    def node(
        self, script: str, *, user: str = _ESCAPED_CODE_USER, check: bool = True,
        node_options: Sequence[str] = (),
    ) -> str:
        """Run *script* with Node in the container, as code that escaped the engine could.

        Without *node_options* it has none of the options of a run: it is then
        code that escaped Node's own restrictions too.
        """
        return _docker(
            "exec", "-u", user, self.container_id, "node", *node_options, "-e", script,
            check=check,
        ).strip()

    def client_shell(self, command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", "exec", _CLIENT_CONTAINER, "sh", "-c", command],
            capture_output=True, text=True, timeout=30,
        )

    def inspect(self) -> dict[str, Any]:
        [description] = json.loads(_docker("inspect", self.container_id))
        return dict(description)

    def filesystem_changes(self) -> str:
        return _docker("diff", self.container_id).strip()

    def look_at_processes(self) -> dict[str, Any]:
        """Describe the supervisor and the run that is going on, with every privilege."""
        processes: dict[str, Any] = json.loads(_docker(
            "exec", "--privileged", "-u", "0", self.container_id, "node", "-e", _DESCRIBE_PROCESSES,
        ))
        return processes

    def describe_processes(self) -> dict[str, Any]:
        """The supervisor and a run, looked at while the run is going on."""
        endless = self.start("while (true);", trades=5)
        processes = self.look_at_processes()
        endless.result(timeout=20)
        return processes


@pytest.fixture(scope="session")
def sandbox() -> Iterator[UserCodeSandbox]:
    container_id = _compose("ps", "-q", "user_code_sandbox")
    if not container_id:
        pytest.exit(
            "The user code sandbox is not running (make user-code-sandbox-attack)", returncode=1,
        )
    _docker("rm", "-f", _CLIENT_CONTAINER, check=False)
    _compose(
        "run", "-d", "--rm", "--no-deps", "--name", _CLIENT_CONTAINER, "relays", "sleep", "900",
    )
    client = subprocess.Popen(
        ["docker", "exec", "-i", _CLIENT_CONTAINER, "python", "-c", _CLIENT_SCRIPT],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        user_code_sandbox = UserCodeSandbox(container_id, client)
        for _ in range(20):
            if user_code_sandbox.run("return [1]", trades=0).get("results") == []:
                break
            time.sleep(0.5)
        else:
            pytest.exit("The user code sandbox does not answer", returncode=1)
        yield user_code_sandbox
    finally:
        client.kill()
        client.wait()
        _docker("rm", "-f", _CLIENT_CONTAINER, check=False)


@pytest.fixture(scope="session")
def processes(sandbox: UserCodeSandbox) -> dict[str, Any]:
    return sandbox.describe_processes()


@pytest.fixture(autouse=True)
def _container_survives(sandbox: UserCodeSandbox) -> Iterator[None]:
    """No attack may stop the supervisor, and the next run must work."""
    before = sandbox.inspect()["State"]["StartedAt"]
    yield
    state = sandbox.inspect()["State"]
    assert state["Running"], state
    assert state["StartedAt"] == before, "the container was started again"
    assert sandbox.run("return [$context.trade.symbol, $context.trade.volume]")["results"] == [{"cells": ["AAPL", -3]}]
