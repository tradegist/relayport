"""Send a user's code to the user code sandbox and read what it answers."""

import json
import socket
import time
from collections.abc import Sequence
from dataclasses import dataclass

from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.context import UserCodeContext, UserCodeRelay
from relay_core.user_code_sandbox.limits import (
    DELIVERY_DEADLINE_S,
    MAX_CODE_BYTES,
    MAX_REPLY_BYTES,
    MAX_REQUEST_BYTES,
    MAX_TRADES,
    PREVIEW_DEADLINE_S,
)
from relay_core.user_code_sandbox.reply import (
    InvalidReplyError,
    RunKind,
    SandboxRefusedError,
    SheetRow,
    SheetRowError,
    parse_reply,
    split_waited_ms,
)
from shared import RelayName, Trade

SOCKET_PATH = "/run/relayport-user-code-sandbox/sandbox.sock"

_RECEIVE_BYTES = 64 * 1024


class UserCodeRequestError(Exception):
    """The code or the trades cannot be sent: trying again gives the same result."""


class SandboxError(Exception):
    """The user code sandbox gave no usable answer: not the fault of the user's code.

    The message is written by the relay and holds nothing of the user's.
    """


class SandboxUnreachableError(SandboxError):
    """There is no connection to the container: it does not run, or it hung up."""


class SandboxBusyError(SandboxError):
    """Too many other runs wait for their turn."""


class SandboxTooSlowError(SandboxError):
    """No answer came before the deadline."""


@dataclass(frozen=True)
class UserCodeInput:
    """One trade the code runs for."""

    trade: Trade
    broker: RelayName
    relay_id: RelayId

    def to_context(self) -> UserCodeContext:
        """What the code reads as ``$context``."""
        return UserCodeContext(
            trade=self.trade, relay=UserCodeRelay(id=self.relay_id, broker=self.broker),
        )


@dataclass(slots=True)
class RunMeasurement:
    """Sizes and times of one run, filled in by ``run_user_code`` as it learns them.

    Also filled in when the run fails, as far as it got. Nothing of the code,
    of a trade or of an answer is in it.
    """

    request_bytes: int = 0
    # What the container says the request waited for its turn, never more
    # than the whole exchange took. None when no reply said so.
    waited_ms: int | None = None
    total_ms: int = 0


def run_user_code(
    code: str,
    inputs: Sequence[UserCodeInput],
    *,
    kind: RunKind,
    deadline_s: float | None = None,
    socket_path: str = SOCKET_PATH,
    measurement: RunMeasurement | None = None,
) -> list[SheetRow | SheetRowError]:
    """Run *code* for each trade in the user code sandbox. Without a trade, only parse it.

    Blocks for up to *deadline_s* (by default 30 s for a delivery and 15 s for
    a preview or a check), the wait for a turn included: call it from a worker
    thread. A ``check`` is sent without a trade.
    See ``parse_reply`` for what a failed trade gives. *measurement*, when
    given, is filled in whatever the outcome.

    Raises:
        UserCodeError: When the user's code failed as a whole.
        UserCodeRequestError: When the code or the trades are too large to send.
        SandboxError: When the container gave no usable answer. Its subclasses
            tell apart the causes that a user can be told about.
    """
    if measurement is None:
        measurement = RunMeasurement()
    request = _build_request(code, inputs, kind)
    measurement.request_bytes = len(request)
    if deadline_s is None:
        deadline_s = DELIVERY_DEADLINE_S if kind == "delivery" else PREVIEW_DEADLINE_S
    started_at = time.monotonic()
    try:
        try:
            line = _exchange(request, socket_path, ends_at=started_at + deadline_s)
        finally:
            measurement.total_ms = int((time.monotonic() - started_at) * 1000)
        waited_ms, reply = split_waited_ms(line)
        # The container is not trusted with more than the relay measured itself.
        measurement.waited_ms = min(waited_ms, measurement.total_ms)
        return parse_reply(reply, kind=kind, trade_count=len(inputs))
    except TimeoutError:
        raise SandboxTooSlowError(
            f"The user code sandbox did not answer within {deadline_s:g} s"
        ) from None
    except OSError as exc:
        raise SandboxUnreachableError(
            f"The user code sandbox cannot be reached: {exc.strerror or type(exc).__name__}"
        ) from exc
    except InvalidReplyError as exc:
        raise SandboxError(f"The user code sandbox's reply was refused: {exc}") from exc
    except SandboxRefusedError as exc:
        error_class = SandboxBusyError if exc.code == "busy" else SandboxError
        raise error_class(f"The user code sandbox did not run the code: {exc}") from exc


def check_code_can_be_sent(code: str) -> None:
    """Refuse code that the container would not take.

    Raises:
        UserCodeRequestError: With a message for the user.
    """
    # As the container counts: a surrogate without its other half takes 3 bytes there.
    if len(code.encode("utf-8", errors="surrogatepass")) > MAX_CODE_BYTES:
        raise UserCodeRequestError(f"The code is longer than {MAX_CODE_BYTES} bytes")
    if "\0" in code:
        raise UserCodeRequestError("The code contains a NUL character")


def _build_request(code: str, inputs: Sequence[UserCodeInput], kind: RunKind) -> bytes:
    if len(inputs) > MAX_TRADES:
        raise UserCodeRequestError(f"{len(inputs)} trades: at most {MAX_TRADES} fit in one run")
    check_code_can_be_sent(code)
    # Through JSON, so that a value reads exactly as in a webhook.
    contexts = [
        json.loads(user_code_input.to_context().model_dump_json()) for user_code_input in inputs
    ]
    # ASCII only, with escapes: the text has no line break and is always valid UTF-8.
    request = f"{kind} {json.dumps({'code': code, 'contexts': contexts})}".encode("ascii")
    if len(request) > MAX_REQUEST_BYTES:
        raise UserCodeRequestError(
            f"The trades need {len(request)} bytes: at most {MAX_REQUEST_BYTES} fit in one run"
        )
    return request + b"\n"


def _exchange(request: bytes, socket_path: str, *, ends_at: float) -> bytes:
    """Send *request* and return the one line that comes back, all before *ends_at*.

    Closing the connection is what cancels the run in the container.
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(_remaining_s(ends_at))
        connection.connect(socket_path)
        connection.settimeout(_remaining_s(ends_at))
        connection.sendall(request)
        received = bytearray()
        while True:
            # The time that is left for everything, not a new limit per read:
            # a reply that arrives byte by byte would otherwise never end.
            connection.settimeout(_remaining_s(ends_at))
            chunk = connection.recv(_RECEIVE_BYTES)
            if not chunk:
                raise InvalidReplyError(
                    "The connection was closed before a complete reply"
                )
            received += chunk
            if len(received) > MAX_REPLY_BYTES + 1:  # its line break
                raise InvalidReplyError(f"The reply is longer than {MAX_REPLY_BYTES} bytes")
            line_end = received.find(b"\n", len(received) - len(chunk))
            if line_end != -1:
                if line_end != len(received) - 1:
                    raise InvalidReplyError("There is data after the reply")
                return bytes(received[:line_end])


def _remaining_s(ends_at: float) -> float:
    remaining_s = ends_at - time.monotonic()
    if remaining_s <= 0:
        raise TimeoutError
    return remaining_s
