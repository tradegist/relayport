"""The exchange with a receiver, against receivers that run on this machine.

Each receiver is a socket that a thread of the test serves, so that it can do
what no HTTP library would: send an answer byte by byte, or never.
"""

import asyncio
import base64
import contextlib
import gzip
import socket
import threading
import time
import traceback
import unittest
import unittest.mock
from collections.abc import Callable

import httpx

from relay_core.notifier.webhook.exchange import (
    MAX_ERROR_BODY_BYTES,
    BrokenConnectionError,
    ConnectError,
    ConnectTimeoutError,
    ExchangeTimeoutError,
    post_to_receiver,
    to_request_url,
)

# Far below what a test may take, far above what this machine needs to answer.
_LIMIT_S = 0.4
_HEADERS = {"Content-Type": "application/json", "X-Signature-256": "sha256=abc"}


class _Receiver:
    """A listening socket whose connections *serve* handles, one thread each."""

    def __init__(self, serve: Callable[[socket.socket, bytes], None]) -> None:
        self._serve = serve
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._server.getsockname()[1]
        self.requests: list[bytes] = []
        self.is_closing = threading.Event()
        self._threads = [threading.Thread(target=self._accept, daemon=True)]
        self._threads[0].start()

    def url(self, path: str = "/hook") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self._server.accept()
            except OSError:
                return
            thread = threading.Thread(target=self._handle, args=(connection,), daemon=True)
            self._threads.append(thread)
            thread.start()

    def _handle(self, connection: socket.socket) -> None:
        with connection:
            request = b""
            try:
                while b"\r\n\r\n" not in request:
                    request += connection.recv(65536)
                self.requests.append(request)
                self._serve(connection, request)
            except OSError:
                # The relay closed the connection: what the tests are about.
                pass

    def close(self) -> None:
        self.is_closing.set()
        # On Linux ``close`` alone does not wake a thread that waits in ``accept``.
        with contextlib.suppress(OSError):
            self._server.shutdown(socket.SHUT_RDWR)
        self._server.close()
        for thread in self._threads:
            thread.join(timeout=5)


def _answer(status_line: str, headers: dict[str, str], body: bytes = b"") -> bytes:
    lines = [f"HTTP/1.1 {status_line}", *(f"{name}: {value}" for name, value in headers.items())]
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + body


class _ExchangeTestCase(unittest.TestCase):
    def receiver(self, serve: Callable[[socket.socket, bytes], None]) -> _Receiver:
        receiver = _Receiver(serve)
        self.addCleanup(receiver.close)
        return receiver

    def answering(self, answer: bytes) -> _Receiver:
        return self.receiver(lambda connection, _: connection.sendall(answer))


class TestAnswers(_ExchangeTestCase):
    def test_status_of_a_success(self) -> None:
        receiver = self.answering(_answer("200 OK", {"Content-Length": "2"}, b"ok"))
        answer = post_to_receiver(receiver.url(), body=b'{"a":1}', headers=_HEADERS)
        self.assertEqual(
            (answer.status, answer.reason_phrase, answer.is_success, answer.body),
            (200, "OK", True, b""),
        )

    def test_request_holds_the_body_and_the_headers_as_given(self) -> None:
        receiver = self.answering(_answer("204 No Content", {}))
        post_to_receiver(receiver.url("/hook?x=1"), body=b'{"a":1}', headers=_HEADERS)
        head, _, body = receiver.requests[0].partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        self.assertEqual(lines[0], "POST /hook?x=1 HTTP/1.1")
        self.assertEqual(body, b'{"a":1}')
        for header in (
            "Content-Type: application/json", "X-Signature-256: sha256=abc",
            "Content-Length: 7", f"Host: 127.0.0.1:{receiver.port}",
            # The answer is read as it comes, so none that must be decompressed.
            "Accept-Encoding: identity",
        ):
            self.assertIn(header, lines)

    def test_body_of_a_success_is_not_read(self) -> None:
        sent = []

        def answer_without_end(connection: socket.socket, _: bytes) -> None:
            connection.sendall(_answer("200 OK", {"Content-Type": "text/plain"}))
            megabyte = b"x" * 1_048_576
            try:
                for _megabyte_number in range(400):
                    connection.sendall(megabyte)
                    sent.append(len(megabyte))
            finally:
                is_done.set()

        is_done = threading.Event()
        receiver = self.receiver(answer_without_end)
        answer = post_to_receiver(receiver.url(), body=b"{}", headers=_HEADERS)
        self.assertEqual((answer.status, answer.body, answer.is_body_cut), (200, b"", False))
        self.assertTrue(is_done.wait(5))
        # The receiver could not go on: the relay closed the connection.
        self.assertLess(sum(sent), 64 * 1_048_576)

    def test_error_answer_is_returned_with_its_body(self) -> None:
        receiver = self.answering(_answer(
            "401 Unauthorized",
            {"Content-Type": "application/json", "X-Request-Id": "req_1", "Content-Length": "15"},
            b'{"error":"bad"}',
        ))
        answer = post_to_receiver(receiver.url(), body=b"{}", headers=_HEADERS)
        self.assertEqual(
            (answer.status, answer.reason_phrase, answer.is_success, answer.body),
            (401, "Unauthorized", False, b'{"error":"bad"}'),
        )
        self.assertEqual(answer.headers["x-request-id"], "req_1")
        self.assertFalse(answer.is_body_cut)

    def test_error_body_is_read_up_to_its_limit_and_no_further(self) -> None:
        sent = []

        def answer_without_end(connection: socket.socket, _: bytes) -> None:
            connection.sendall(_answer("500 Internal Server Error", {"Content-Type": "text/plain"}))
            megabyte = b"y" * 1_048_576
            try:
                for _megabyte_number in range(400):
                    connection.sendall(megabyte)
                    sent.append(len(megabyte))
            finally:
                is_done.set()

        is_done = threading.Event()
        receiver = self.receiver(answer_without_end)
        answer = post_to_receiver(receiver.url(), body=b"{}", headers=_HEADERS)
        self.assertEqual(answer.body, b"y" * MAX_ERROR_BODY_BYTES)
        self.assertTrue(answer.is_body_cut)
        self.assertTrue(is_done.wait(5))
        self.assertLess(sum(sent), 64 * 1_048_576)

    def test_compressed_error_body_is_not_decompressed(self) -> None:
        compressed = gzip.compress(b"\0" * 50_000_000)
        receiver = self.answering(_answer(
            "500 Internal Server Error",
            {
                "Content-Type": "text/plain", "Content-Encoding": "gzip",
                "Content-Length": str(len(compressed)),
            },
            compressed,
        ))
        answer = post_to_receiver(receiver.url(), body=b"{}", headers=_HEADERS)
        self.assertEqual(answer.body, compressed[:MAX_ERROR_BODY_BYTES])
        self.assertEqual(answer.headers["content-encoding"], "gzip")

    def test_bytes_that_are_not_utf8_leave_text_that_can_be_written(self) -> None:
        """The reason and the headers go into errors and alert emails, which are sent as UTF-8."""
        receiver = self.answering(
            b"HTTP/1.1 500 b\xff \xc3\xa9\r\nX-Request-Id: req\xff \xc3\xa9\r\nContent-Length: 0\r\n\r\n",
        )
        answer = post_to_receiver(receiver.url(), body=b"{}", headers=_HEADERS)
        self.assertEqual(
            (answer.reason_phrase, answer.headers["x-request-id"]), ("b\ufffd é", "req\ufffd é"),
        )

    def test_redirect_is_not_followed(self) -> None:
        elsewhere = self.answering(_answer("200 OK", {"Content-Length": "0"}))
        receiver = self.answering(
            _answer("302 Found", {"Location": elsewhere.url(), "Content-Length": "0"}),
        )
        answer = post_to_receiver(receiver.url(), body=b"{}", headers=_HEADERS)
        self.assertEqual((answer.status, answer.is_success), (302, False))
        self.assertEqual(elsewhere.requests, [])


class TestCredentialsInTheAddress(_ExchangeTestCase):
    """A user and a password in the address are sent as Basic credentials, in UTF-8."""

    def _sent_authorization(self, user_and_password: str, headers: dict[str, str]) -> list[str]:
        receiver = self.answering(_answer("204 No Content", {}))
        post_to_receiver(
            f"http://{user_and_password}127.0.0.1:{receiver.port}/hook", body=b"{}", headers=headers,
        )
        head = receiver.requests[0].partition(b"\r\n\r\n")[0].decode()
        request_line, *lines = head.split("\r\n")
        self.assertEqual(request_line, "POST /hook HTTP/1.1")
        self.assertIn(f"Host: 127.0.0.1:{receiver.port}", lines)
        return [
            line.partition(": ")[2] for line in lines if line.lower().startswith("authorization:")
        ]

    def test_header_holds_the_user_and_the_password_in_utf8(self) -> None:
        for user_and_password, credentials in (
            ("user:password@", "user:password"),
            ("user:p%C3%A9@", "user:pé"),
            ("user:p%E2%82%AC@", "user:p€"),
            ("a%3Ab:password@", "a:b:password"),
            ("token@", "token:"),
            (":password@", ":password"),
        ):
            with self.subTest(user_and_password):
                [authorization] = self._sent_authorization(user_and_password, _HEADERS)
                scheme, _, encoded = authorization.partition(" ")
                self.assertEqual(
                    (scheme, base64.b64decode(encoded).decode()), ("Basic", credentials),
                )

    def test_address_wins_over_an_authorization_header(self) -> None:
        for name in ("Authorization", "authorization"):
            with self.subTest(name):
                [authorization] = self._sent_authorization(
                    "user:password@", {**_HEADERS, name: "Bearer abc"},
                )
                self.assertEqual(authorization, "Basic dXNlcjpwYXNzd29yZA==")

    def test_address_without_them_leaves_the_header_as_given(self) -> None:
        for no_credentials in ("", "@", ":@"):
            with self.subTest(no_credentials):
                self.assertEqual(self._sent_authorization(no_credentials, _HEADERS), [])
                self.assertEqual(
                    self._sent_authorization(
                        no_credentials, {**_HEADERS, "Authorization": "Bearer abc"},
                    ),
                    ["Bearer abc"],
                )


class TestDeadline(_ExchangeTestCase):
    """Whatever the receiver does, the exchange ends when its time is up."""

    def _assert_ends_in_time(self, receiver: _Receiver, error: type[Exception]) -> None:
        started_at = time.monotonic()
        with self.assertRaises(error):
            post_to_receiver(receiver.url(), body=b"{}", headers=_HEADERS, limit_s=_LIMIT_S)
        self.assertLess(time.monotonic() - started_at, _LIMIT_S + 1.0)

    def _drip(self, receiver_is_closing: threading.Event, connection: socket.socket, data: bytes) -> None:
        """One byte at a time, each well within any limit on a single read."""
        for byte in data:
            if receiver_is_closing.wait(0.02):
                return
            connection.sendall(bytes([byte]))

    def test_receiver_that_never_answers(self) -> None:
        def say_nothing(connection: socket.socket, _: bytes) -> None:
            receiver.is_closing.wait(10)

        receiver = self.receiver(say_nothing)
        self._assert_ends_in_time(receiver, ExchangeTimeoutError)

    def test_status_line_and_headers_sent_byte_by_byte(self) -> None:
        head = _answer("200 OK", {f"X-Header-{number}": "x" * 50 for number in range(50)})
        receiver = self.receiver(
            lambda connection, _: self._drip(receiver.is_closing, connection, head),
        )
        self._assert_ends_in_time(receiver, ExchangeTimeoutError)

    def test_error_body_sent_byte_by_byte(self) -> None:
        def drip_body(connection: socket.socket, _: bytes) -> None:
            connection.sendall(_answer("500 Internal Server Error", {"Content-Type": "text/plain"}))
            self._drip(receiver.is_closing, connection, b"z" * 10_000)

        receiver = self.receiver(drip_body)
        self._assert_ends_in_time(receiver, ExchangeTimeoutError)

    def test_name_that_is_not_looked_up_in_time(self) -> None:
        may_answer = threading.Event()
        self.addCleanup(may_answer.set)

        def look_up_slowly(*args: object, **kwargs: object) -> list[object]:
            may_answer.wait(10)
            raise socket.gaierror("too late")

        started_at = time.monotonic()
        with unittest.mock.patch("socket.getaddrinfo", new=look_up_slowly), \
             self.assertRaises(ConnectTimeoutError):
            post_to_receiver(
                "http://receiver.invalid/hook", body=b"{}", headers=_HEADERS,
                limit_s=5, connect_limit_s=0.2,
            )
        # The call does not wait for the thread of the look-up.
        self.assertLess(time.monotonic() - started_at, 2.0)


class TestNoConnection(_ExchangeTestCase):
    def test_port_where_nothing_listens(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
        with self.assertRaises(ConnectError) as raised:
            post_to_receiver(f"http://127.0.0.1:{port}/hook?token=SECRET", body=b"{}", headers=_HEADERS)
        self.assertNotIn("SECRET", str(raised.exception))
        self.assertNotIn("127.0.0.1", str(raised.exception))

    def test_name_that_does_not_exist(self) -> None:
        with unittest.mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("unknown")), \
             self.assertRaises(ConnectError):
            post_to_receiver("http://receiver.invalid/hook", body=b"{}", headers=_HEADERS)

    def test_connection_closed_before_an_answer(self) -> None:
        receiver = self.receiver(lambda connection, _: None)
        with self.assertRaises(BrokenConnectionError):
            post_to_receiver(receiver.url(), body=b"{}", headers=_HEADERS)

    def test_answer_that_is_not_http(self) -> None:
        receiver = self.answering(b"SSH-2.0-OpenSSH_9.6\r\n\r\n")
        with self.assertRaises(BrokenConnectionError) as raised:
            post_to_receiver(receiver.url(), body=b"{}", headers=_HEADERS)
        self.assertNotIn("SSH", str(raised.exception))


class TestCallingThread(unittest.TestCase):
    def test_refuses_the_thread_of_a_running_event_loop(self) -> None:
        async def send_from_the_event_loop() -> None:
            post_to_receiver("http://127.0.0.1:1/hook", body=b"{}", headers=_HEADERS)

        with self.assertRaisesRegex(RuntimeError, "worker thread"):
            asyncio.run(send_from_the_event_loop())

    def test_leaves_no_event_loop_and_no_thread_behind(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
        before = threading.active_count()
        for _attempt in range(20):
            with self.assertRaises(ConnectError):
                post_to_receiver(f"http://127.0.0.1:{port}/hook", body=b"{}", headers=_HEADERS)
        self.assertLessEqual(threading.active_count(), before + 1)


class TestRequestUrl(unittest.TestCase):
    def test_path_and_query_are_written_as_httpx_writes_them(self) -> None:
        """The settings check an address with httpx, and receivers got it so until now."""
        for url in (
            "https://example.com/hook",
            "https://example.com/a%2Fb/c?x=1%3D%3D&y=a+b&z=%26%2B",
            "https://example.com/päth/ü?q=é",
            "https://exämple.com/h?a=b#fragment",
            "https://example.com:8443/a b?c=d e",
            "http://[::1]:9000/debug/webhook/x",
            "https://example.com/%7Euser/%41?k=%7E",
            "https://example.com/?a=%",
            "https://example.com/hook?sig=a/b+c==&t=%20",
        ):
            with self.subTest(url=url):
                expected = httpx.URL(url)
                request_url = to_request_url(url)
                self.assertEqual(request_url.raw_path_qs.encode(), expected.raw_path)
                self.assertEqual(request_url.raw_host, expected.raw_host.decode())
                self.assertEqual(request_url.explicit_port, expected.port)

    def test_address_that_cannot_be_read_is_not_quoted(self) -> None:
        """httpx takes the start of such a password for the port, and quotes it."""
        for url in (
            "http://bob:pass/word@example.com/hook/PATHTOKEN",
            "http://bob:pass#word@example.com/hook/PATHTOKEN",
            "http://bob:pass?word@example.com/hook/PATHTOKEN",
        ):
            with self.subTest(url=url), self.assertRaises(httpx.InvalidURL) as raised:
                post_to_receiver(url, body=b"{}", headers=_HEADERS)
            self.assertIn("not a valid URL", str(raised.exception))
            shown = "".join(traceback.format_exception(raised.exception))
            # The traceback shows the lines of this file, never a value.
            self.assertNotIn("Invalid port", shown)
            self.assertNotIn("'pass'", shown)

