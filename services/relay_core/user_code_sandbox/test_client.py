"""The client against a container that answers well, badly, slowly or not at all."""

import contextlib
import json
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.client import (
    SandboxError,
    UserCodeInput,
    UserCodeRequestError,
    run_user_code,
)
from relay_core.user_code_sandbox.limits import MAX_REPLY_BYTES
from relay_core.user_code_sandbox.reply import SheetRow, UserCodeError
from shared import BuySell, Trade

Handler = Callable[[socket.socket], None]


class FakeSandbox:
    """A Unix socket where each connection is handed to *handler* in a thread."""

    def __init__(self, path: str, handler: Handler) -> None:
        self.path = path
        self.requests: list[bytes] = []
        self.hung_up = threading.Event()
        self._handler = handler
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(path)
        self._listener.listen()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        # The test closing the listener ends the accept, the client leaving ends a send.
        with contextlib.suppress(OSError):
            connection, _ = self._listener.accept()
            with connection, connection.makefile("rb") as lines:
                self.requests.append(lines.readline())
                try:
                    self._handler(connection)
                except OSError:
                    self.hung_up.set()
                    return
                if lines.read(1) == b"":
                    self.hung_up.set()

    def close(self) -> None:
        self._listener.close()
        self._thread.join(timeout=2)


StartSandbox = Callable[[Handler], FakeSandbox]


@pytest.fixture
def start_sandbox() -> Iterator[StartSandbox]:
    sandboxes: list[FakeSandbox] = []
    with tempfile.TemporaryDirectory(prefix="sandbox-") as directory:
        def start(handler: Handler) -> FakeSandbox:
            sandbox = FakeSandbox(str(Path(directory) / f"{len(sandboxes)}.sock"), handler)
            sandboxes.append(sandbox)
            return sandbox

        yield start
        for sandbox in sandboxes:
            sandbox.close()


def _send(data: bytes) -> Handler:
    return lambda connection: connection.sendall(data)


def _reply(value: object) -> Handler:
    return _send(json.dumps(value).encode() + b"\n")


def _input(**raw: object) -> UserCodeInput:
    trade = Trade(
        orderId="1", symbol="AAPL", assetClass="equity", side=BuySell.SELL, price=10, volume=3,
        cost=30, fee=1, fillCount=1, execIds=["e1"], timestamp="2026-01-02T03:04:05Z",
        source="flex", raw=raw,
    )
    return UserCodeInput(trade=trade, broker="ibkr", relay_id=RelayId("my-relay"))


def test_sends_the_trade_as_a_webhook_names_it(start_sandbox: StartSandbox) -> None:
    sandbox = start_sandbox(_reply({"results": [{"cells": ["AAPL", -3]}]}))
    code = "return [symbol,\nvolume] // é"
    rows = run_user_code(
        code, [_input(accountId="UXXXXXXX")], kind="delivery", socket_path=sandbox.path,
    )
    assert rows == [SheetRow(["AAPL", -3])]
    [line] = sandbox.requests
    assert line.count(b"\n") == 1
    kind, _, content = line.partition(b" ")
    request = json.loads(content)
    assert (kind, request["code"]) == (b"delivery", code)
    [trade] = request["trades"]
    assert trade["volume"] == -3
    assert trade["cost"] == 30
    assert trade["raw"] == {"accountId": "UXXXXXXX"}
    assert (trade["broker"], trade["relayId"]) == ("ibkr", "my-relay")
    assert set(trade) == {*Trade.model_fields, "broker", "relayId"}


def test_error_of_the_code_is_not_an_error_of_the_container(start_sandbox: StartSandbox) -> None:
    sandbox = start_sandbox(_reply({"error": {"code": "syntax_error", "message": "x", "line": 2}}))
    with pytest.raises(UserCodeError):
        run_user_code("return [", [], kind="preview", socket_path=sandbox.path)


class TestRequestThatCannotBeSent:
    def _refused(self, message: str, code: str = "return [1]", *inputs: UserCodeInput) -> None:
        with pytest.raises(UserCodeRequestError, match=message):
            run_user_code(code, inputs, kind="preview", socket_path="/nowhere")

    def test_too_much_code(self) -> None:
        self._refused("10240 bytes", "é" * 5121)

    def test_too_much_code_in_unpaired_surrogates(self) -> None:
        # 3 bytes each for the container, which would refuse the request.
        self._refused("10240 bytes", "\ud800" * 3414)

    def test_code_with_a_nul_character(self) -> None:
        self._refused("NUL", "return [1]\0hidden")

    def test_too_many_trades(self) -> None:
        self._refused("at most 25", "return [1]", *[_input()] * 26)

    def test_trades_that_are_too_large(self) -> None:
        self._refused("1048576 fit", "return [1]", _input(text="x" * 1024 * 1024))


class TestContainerThatMisbehaves:
    def _refused(
        self, sandbox: FakeSandbox, message: str, *, deadline_s: float = 5,
    ) -> float:
        """Check that the reply is refused with *message*; return how long it took."""
        started_at = time.monotonic()
        with pytest.raises(SandboxError, match=message):
            run_user_code(
                "return [1]", [_input()], kind="delivery",
                deadline_s=deadline_s, socket_path=sandbox.path,
            )
        return time.monotonic() - started_at

    def test_never_answers(self, start_sandbox: StartSandbox) -> None:
        sandbox = start_sandbox(lambda _: None)
        assert self._refused(sandbox, "within 0.2 s", deadline_s=0.2) < 1
        # What cancels the run in the container.
        assert sandbox.hung_up.wait(1)

    def test_answers_byte_by_byte(self, start_sandbox: StartSandbox) -> None:
        """Each read gets something in time; only a limit on the whole ends it."""
        def drip(connection: socket.socket) -> None:
            while True:
                connection.sendall(b" ")
                time.sleep(0.02)

        assert self._refused(start_sandbox(drip), "within 0.3 s", deadline_s=0.3) < 1

    def test_answers_without_end(self, start_sandbox: StartSandbox) -> None:
        sent_bytes = 0

        def flood(connection: socket.socket) -> None:
            nonlocal sent_bytes
            while True:
                connection.sendall(b"x" * 65536)
                sent_bytes += 65536

        self._refused(start_sandbox(flood), "longer than 1048576 bytes")
        # The client stopped reading: what was sent beyond the limit is in buffers.
        assert sent_bytes < 3 * MAX_REPLY_BYTES

    def test_reply_one_byte_too_long(self, start_sandbox: StartSandbox) -> None:
        self._refused(start_sandbox(_send(b"x" * (MAX_REPLY_BYTES + 1) + b"\n")), "longer than")

    def test_answers_with_garbage(self, start_sandbox: StartSandbox) -> None:
        self._refused(start_sandbox(_send(b"\x00\xffgarbage\n")), "invalid field")

    def test_hangs_up_without_an_answer(self, start_sandbox: StartSandbox) -> None:
        def hang_up(connection: socket.socket) -> None:
            connection.shutdown(socket.SHUT_RDWR)

        self._refused(start_sandbox(hang_up), "closed before a complete reply")

    def test_hangs_up_in_the_middle(self, start_sandbox: StartSandbox) -> None:
        def send_half(connection: socket.socket) -> None:
            connection.sendall(b'{"results":[')
            connection.shutdown(socket.SHUT_RDWR)

        self._refused(start_sandbox(send_half), "closed before a complete reply")

    def test_sends_two_replies(self, start_sandbox: StartSandbox) -> None:
        reply = b'{"results":[{"cells":[1]}]}\n'
        self._refused(start_sandbox(_send(reply + reply)), "data after the reply")

    def test_is_busy(self, start_sandbox: StartSandbox) -> None:
        sandbox = start_sandbox(_reply({"error": {"code": "busy", "message": "m", "line": None}}))
        self._refused(sandbox, "did not run the code: busy$")

    def test_cannot_start_the_run(self, start_sandbox: StartSandbox) -> None:
        refusal = {"code": "not_started", "message": "m", "line": None}
        sandbox = start_sandbox(_reply({"error": refusal}))
        self._refused(sandbox, "did not run the code: not_started$")

    def test_refusal_keeps_nothing_of_the_reply_but_its_code(
        self, start_sandbox: StartSandbox,
    ) -> None:
        text = "AAPL sell 3 @ 10 account UXXXXXXX"
        refusal = {"code": "invalid_request", "message": text, "line": None}
        sandbox = start_sandbox(_reply({"error": refusal}))
        with pytest.raises(SandboxError) as raised:
            run_user_code("return [1]", [_input()], kind="delivery", socket_path=sandbox.path)
        assert str(raised.value) == "The user code sandbox did not run the code: invalid_request"
        assert str(raised.value.__cause__) == "invalid_request"

    def test_is_not_there(self) -> None:
        with pytest.raises(SandboxError, match="cannot be reached: No such file"):
            run_user_code("return [1]", [], kind="preview", socket_path="/nowhere/sandbox.sock")
