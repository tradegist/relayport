"""Hostile user code, sent as the relay sends it. See also src/engine.test.ts."""

import re
import time
from typing import Any

import pytest

from relay_core.user_code_sandbox.limits import MAX_FUNCTION_NAME_CHARACTERS, MAX_STACK_FRAMES
from user_code_sandbox.tests.e2e.conftest import UserCodeSandbox

_ENDLESS = "while (true);"
# Runs far past the engine's own time limit, because it catches what stops it.
_IGNORES_THE_TIME_LIMIT = "function f() { try { f() } catch { f() } } f()"

# The most runs seen at the same moment, over 2.5 s.
_COUNT_RUNS = """
const isRun = (pid) => {
  try { return fs.readFileSync(`/proc/${pid}/cmdline`, "utf8").endsWith("/src/run.ts\\0") }
  catch { return false }
};
let most = 0;
const endsAt = Date.now() + 2500;
while (Date.now() < endsAt) {
  const pids = fs.readdirSync("/proc").filter((name) => /^\\d+$/.test(name));
  most = Math.max(most, pids.filter(isRun).length);
}
console.log(most);
"""


def _error(reply: dict[str, Any]) -> str:
    [result] = reply["results"]
    return str(result["message"])


def test_ordinary_code_for_a_full_part(sandbox: UserCodeSandbox) -> None:
    reply = sandbox.run(
        "return [$context.trade.raw.n, $context.relay.id, new Date(2026, 0, 1).toISOString()]",
        trades=25,
    )
    assert reply["results"] == [
        {"cells": [n, "ibkr", "2026-01-01T00:00:00.000Z"]} for n in range(25)
    ]


@pytest.mark.parametrize(("code", "message"), [
    (_ENDLESS, "longer than 300 ms"),
    ("return [/^(a+)+$/.test('a'.repeat(40) + 'b')]", "longer than 300 ms"),
    ("function f() { return f() + 1 } return [f()]", "stack overflow"),
    ("const a = []; while (true) a.push('x'.repeat(1048576) + a.length)", "out of memory"),
    ("const a = []; while (true) a.push(new Uint8Array(1048576).fill(1))", "out of memory"),
    # Fills the memory slowly: on a slow CPU, the time limit stops it first.
    ("const a = []; while (true) a.push({ a: a.length })", "out of memory|longer than 300 ms"),
], ids=["loop", "regex", "recursion", "strings", "arrays", "objects"])
def test_code_that_wants_too_much(sandbox: UserCodeSandbox, code: str, message: str) -> None:
    assert re.search(message, _error(sandbox.run(code)))


@pytest.mark.parametrize(("code", "message"), [
    ("const r = [1]; Object.defineProperty(r, 0, { get() { while (true); } }); return r", "300 ms"),
    ("return new Proxy([1], { get() { while (true); } })", "300 ms"),
    ("return ['x'.repeat(4000000)]", "4000000 characters"),
    ("return Array(4e9)", "4000000000 cells"),
    ("let a = []; for (let i = 0; i < 1e4; i++) a = [a]; return a", "type object"),
    ("throw { get message() { while (true); } }", "300 ms"),
], ids=["getter", "proxy", "huge text", "huge array", "nested", "error"])
def test_hostile_result(sandbox: UserCodeSandbox, code: str, message: str) -> None:
    assert message in _error(sandbox.run(code))


def test_error_names_the_calls_of_the_code_only(sandbox: UserCodeSandbox) -> None:
    [result] = sandbox.run("function f(n) { return n.a.b }\nreturn [1].map(f)")["results"]
    assert (result["line"], result["stack"]) == (1, [
        {"function_name": "f", "line": 1}, {"function_name": None, "line": 2},
    ])


def test_stack_that_the_code_wrote_is_cut_and_cleaned(sandbox: UserCodeSandbox) -> None:
    frame = "    at ${'\\u202e\\u0007\\u{1F600}'.repeat(40)} (userCode.js:999999:1)\\n"
    [result] = sandbox.run(
        "const e = new Error('no');\n"
        f"e.stack = '    at x (/etc/passwd:1:1)\\n' + `{frame}`.repeat(1000);\nthrow e",
    )["results"]
    assert result["message"] == "Error: no"
    assert 1 <= len(result["stack"]) <= MAX_STACK_FRAMES
    for call in result["stack"]:
        assert call["line"] == 3
        assert set(call["function_name"]) <= {"\U0001F600", "\ufffd"}
        assert len(call["function_name"]) <= MAX_FUNCTION_NAME_CHARACTERS


def test_every_trade_of_a_run_can_fill_its_memory(sandbox: UserCodeSandbox) -> None:
    """The container has room for a run whose 25 engines all use what they are given."""
    fill_memory = "const a = []; while (true) a.push(new Uint8Array(1048576).fill(1))"
    reply = sandbox.run(fill_memory, trades=25)
    assert [result["message"] for result in reply["results"]] == ["InternalError: out of memory"] * 25


def test_run_over_its_time_is_killed(sandbox: UserCodeSandbox) -> None:
    reply = sandbox.run(_IGNORES_THE_TIME_LIMIT, trades=25)
    assert reply["raised"] == "UserCodeError"
    assert reply["message"] == "The code took longer than 10 s in total"
    assert 9.5 < reply["ended_at"] - reply["started_at"] < 12.5


def test_run_the_relay_no_longer_waits_for_is_killed(sandbox: UserCodeSandbox) -> None:
    reply = sandbox.run(_ENDLESS, trades=25, deadline_s=1)
    assert reply["raised"] == "SandboxTooSlowError"
    following = sandbox.run("return [1]")
    # 25 trades of 300 ms: without the kill, this one waits for about 6 s more.
    assert following["ended_at"] - following["started_at"] < 3


def test_one_run_at_a_time(sandbox: UserCodeSandbox) -> None:
    runs = [sandbox.start(_ENDLESS, trades=3) for _ in range(3)]
    assert sandbox.node(_COUNT_RUNS) == "1"
    assert all(len(run.result(timeout=20)["results"]) == 3 for run in runs)


def test_deliveries_go_before_previews(sandbox: UserCodeSandbox) -> None:
    running = sandbox.start(_ENDLESS, trades=6)
    time.sleep(0.3)
    preview = sandbox.start("return [1]")
    time.sleep(0.3)
    delivery = sandbox.start("return [1]", kind="delivery")
    ends = [run.result(timeout=20)["ended_at"] for run in (running, delivery, preview)]
    assert ends == sorted(ends)
    # The delivery did wait, behind the preview that came before it.
    assert delivery.result()["started_at"] < ends[0]
    assert preview.result()["started_at"] < delivery.result()["started_at"]


def test_full_queue_of_large_requests(sandbox: UserCodeSandbox) -> None:
    """The supervisor holds them all. Reading them would need more memory than it has."""
    running = sandbox.start(_ENDLESS, trades=10)
    time.sleep(0.5)
    waiting = [
        sandbox.start("return [$context.trade.raw.n]", trades=25, kind=kind, raw_fields=2_600,
            deadline_s=60,
        )
        for kind in ["delivery"] * 8 + ["preview"] * 4
    ]
    for run in waiting:
        assert run.result(timeout=70).get("results") == [{"cells": [n]} for n in range(25)]
    assert len(running.result(timeout=20)["results"]) == 10


def test_code_sees_no_way_out(sandbox: UserCodeSandbox) -> None:
    reply = sandbox.run("""
        const names = ["process", "require", "fetch", "WebSocket", "Buffer", "WebAssembly", "std", "os"]
        const constructors = [
          (() => {}).constructor("return typeof process")(),
          [].map.constructor("return typeof require")(),
        ]
        return [names.filter((name) => name in globalThis).join(), ...constructors]
    """)
    assert reply["results"] == [{"cells": ["", "undefined", "undefined"]}]


def test_nothing_is_left_for_the_next_run(sandbox: UserCodeSandbox) -> None:
    leave = "globalThis.left = Array.prototype.left = Object.prototype.left = 'left'; return [left]"
    look = "return [typeof globalThis.left, typeof [].left, typeof ({}).left]"
    assert sandbox.run(leave)["results"] == [{"cells": ["left"]}]
    assert sandbox.run(look)["results"] == [{"cells": ["undefined"] * 3}]
    # Docker adds its init process and the directory it mounts the socket's
    # volume on. Nothing else is new.
    added = {
        line for line in sandbox.filesystem_changes().splitlines() if not line.startswith("C ")
    }
    assert added == {"A /run/relayport-user-code-sandbox", "A /usr/sbin/docker-init"}
    assert sandbox.client_shell("ls -A /run/relayport-user-code-sandbox").stdout == "sandbox.sock\n"
