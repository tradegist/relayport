"""A stand-in for the user code sandbox's container.

Named ``test_*`` so that it stays out of the Docker image like every other
test file. It holds no tests.
"""

import contextlib
import json
import socket
import threading
from collections.abc import Callable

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
        # Closing the listener does not end an accept on every system: it looks
        # again whether it is closed.
        self._listener.settimeout(0.1)
        self._is_closed = False
        self._thread = threading.Thread(target=self._accept_until_closed, daemon=True)
        self._thread.start()

    def _accept_until_closed(self) -> None:
        while not self._is_closed:
            try:
                connection, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            connection.settimeout(None)
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        # The client leaving ends a read or a send.
        with contextlib.suppress(OSError), connection, connection.makefile("rb") as lines:
            self.requests.append(lines.readline())
            try:
                self._handler(connection)
            except OSError:
                self.hung_up.set()
                return
            if lines.read(1) == b"":
                self.hung_up.set()

    def close(self) -> None:
        self._is_closed = True
        self._thread.join(timeout=2)
        self._listener.close()


def send(data: bytes) -> Handler:
    return lambda connection: connection.sendall(data)


def reply_with(value: object, *, waited_ms: int = 0) -> Handler:
    """Answer as the container does: the time waited, then the reply of the run."""
    return send(f"{waited_ms} ".encode() + json.dumps(value).encode() + b"\n")
