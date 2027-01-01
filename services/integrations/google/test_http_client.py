"""Unit tests for one request to Google and what its answer means."""

import json
import ssl
import unittest
import unittest.mock
from collections.abc import Callable, Iterator

import httpx

from integrations.google import http_client
from integrations.google.errors import (
    AccessTokenRefusedError,
    GoogleAnswerCutOffError,
    GoogleClientRefusedError,
    GoogleNoAnswerError,
    GoogleNotReachedError,
    GoogleTooManyRequestsError,
    GoogleUnavailableError,
)
from integrations.google.http_client import (
    DEADLINE_S,
    MAX_ANSWER_BYTES,
    GoogleAnswer,
    GoogleModel,
    api_error,
    parse_answer,
    send_to_google,
)
from integrations.google.test_support import drive_error, sheets_error
from relay_core.tls_context import get_tls_context

_URL = "https://www.googleapis.com/drive/v3/files/secret-file-id"


class _Chunks(httpx.SyncByteStream):
    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        return self._chunks


class TestSendToGoogle(unittest.TestCase):
    def _send(
        self, handler: Callable[[httpx.Request], httpx.Response], *,
        json_body: dict[str, object] | None = None, deadline_s: float = DEADLINE_S,
    ) -> GoogleAnswer:
        def open_client() -> httpx.Client:
            # The product's own client, with another transport.
            client = real_open_client()
            client._transport = httpx.MockTransport(handler)
            return client

        real_open_client = http_client._open_client
        with unittest.mock.patch.object(http_client, "_open_client", open_client):
            return send_to_google(
                "GET", _URL, access_token="secret-token", json_body=json_body,
                deadline_s=deadline_s,
            )

    def test_returns_an_answer_of_any_status(self) -> None:
        answer = self._send(lambda _: httpx.Response(503, content=b"down"))
        self.assertEqual((answer.status, answer.body), (503, b"down"))
        self.assertNotIn("down", repr(answer))

    def test_token_goes_in_the_header(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers["Authorization"])
            return httpx.Response(200)

        self._send(handler)
        self.assertEqual(seen, ["Bearer secret-token"])

    def test_network_errors_are_unavailable_and_say_nothing_of_the_request(self) -> None:
        errors = (
            httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError,
        )
        for error_type in errors:
            def handler(request: httpx.Request, error: type[httpx.TransportError] = error_type) -> httpx.Response:
                raise error(f"failed for {request.url}", request=request)

            with self.subTest(error_type=error_type), \
                 self.assertRaises(GoogleUnavailableError) as ctx:
                self._send(handler)
            self.assertIn(error_type.__name__, str(ctx.exception))
            self.assertNotIn("secret", str(ctx.exception))
            # Neither in a traceback.
            self.assertIsNone(ctx.exception.__cause__)
            self.assertTrue(ctx.exception.__suppress_context__)

    def test_a_failure_says_how_far_the_request_got(self) -> None:
        """A write that may have arrived must be told from one that did not leave."""
        cases: list[tuple[type[httpx.TransportError], type[GoogleUnavailableError]]] = [
            (httpx.ConnectError, GoogleNotReachedError),
            (httpx.ConnectTimeout, GoogleNotReachedError),
            (httpx.PoolTimeout, GoogleNotReachedError),
            (httpx.ReadTimeout, GoogleNoAnswerError),
            (httpx.ReadError, GoogleNoAnswerError),
            (httpx.WriteTimeout, GoogleNoAnswerError),
            (httpx.WriteError, GoogleNoAnswerError),
            (httpx.RemoteProtocolError, GoogleNoAnswerError),
        ]
        for raised, expected in cases:
            def handler(request: httpx.Request, error: type[httpx.TransportError] = raised) -> httpx.Response:
                raise error("failed", request=request)

            with self.subTest(raised=raised), self.assertRaises(GoogleUnavailableError) as ctx:
                self._send(handler)
            self.assertIs(type(ctx.exception), expected)

    def test_answer_that_breaks_off_keeps_its_status(self) -> None:
        def breaks() -> Iterator[bytes]:
            yield b"{"
            raise httpx.ReadError("connection lost")

        with self.assertRaises(GoogleAnswerCutOffError) as ctx:
            self._send(lambda _: httpx.Response(200, stream=_Chunks(breaks())))
        self.assertEqual(ctx.exception.status, 200)

    def test_redirect_is_not_followed(self) -> None:
        """The token would go to the address it names."""
        urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            urls.append(str(request.url))
            return httpx.Response(302, headers={"Location": "https://elsewhere.example.com/"})

        self.assertEqual(self._send(handler).status, 302)
        self.assertEqual(urls, [_URL])

    def test_answer_that_is_too_large_is_cut_off(self) -> None:
        read_bytes = 0

        def endless() -> Iterator[bytes]:
            nonlocal read_bytes
            while True:
                read_bytes += 65536
                yield b"x" * 65536

        with self.assertRaisesRegex(GoogleUnavailableError, "too large"):
            self._send(lambda _: httpx.Response(200, stream=_Chunks(endless())))
        self.assertLessEqual(read_bytes, MAX_ANSWER_BYTES + 2 * 65536)

    def test_answer_that_drips_ends_at_the_deadline(self) -> None:
        clock = iter(range(0, 1000, 8))

        def drip() -> Iterator[bytes]:
            while True:
                yield b"x"

        with unittest.mock.patch(
            "integrations.google.http_client.time.monotonic", lambda: next(clock),
        ), \
             self.assertRaisesRegex(GoogleUnavailableError, "too long"):
            self._send(lambda _: httpx.Response(200, stream=_Chunks(drip())))

    def test_requests_have_a_timeout(self) -> None:
        with http_client._open_client() as client:
            self.assertIsNotNone(client.timeout.connect)
            self.assertIsNotNone(client.timeout.read)
            self.assertIsNotNone(client.timeout.write)

    def test_requests_build_one_tls_context_and_follow_no_redirect(self) -> None:
        get_tls_context.cache_clear()
        self.addCleanup(get_tls_context.cache_clear)
        with unittest.mock.patch(
            "ssl.create_default_context", wraps=ssl.create_default_context,
        ) as build:
            for _ in range(3):
                answer = self._send(
                    lambda _: httpx.Response(302, headers={"Location": "https://example.com"}),
                )
                self.assertEqual(answer.status, 302)
        self.assertEqual(build.call_count, 1)

    def test_timeouts_of_one_request_stay_within_its_deadline(self) -> None:
        for deadline_s in (4.0, 20.0, 60.0):
            timeouts: list[dict[str, float]] = []

            def handler(
                request: httpx.Request, seen: list[dict[str, float]] = timeouts,
            ) -> httpx.Response:
                seen.append(request.extensions["timeout"])
                return httpx.Response(200)

            with self.subTest(deadline_s=deadline_s):
                self._send(handler, deadline_s=deadline_s)
                (timeout,) = timeouts
                self.assertLessEqual(timeout["connect"] + timeout["read"], deadline_s)
                self.assertGreaterEqual(timeout["read"], deadline_s / 2)

    def test_json_body(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200)

        self._send(handler, json_body={"cell": "é =1+1"})
        self.assertEqual(json.loads(requests[0].content), {"cell": "é =1+1"})
        self.assertEqual(requests[0].headers["Content-Type"], "application/json")
        with self.assertRaises(ValueError):
            self._send(handler, json_body={"cell": float("nan")})
        self.assertEqual(len(requests), 1)


class _Token(GoogleModel):
    access_token: str
    expires_in: int


class TestParseAnswer(unittest.TestCase):
    def test_unexpected_answers_are_unavailable_and_not_quoted(self) -> None:
        for body in (b"", b"<html>", b"[]", b'{"access_token":"ya29.secret","expires_in":"soon"}'):
            with self.subTest(body=body), self.assertRaises(GoogleUnavailableError) as ctx:
                parse_answer(_Token, GoogleAnswer(200, body))
            self.assertNotIn("secret", str(ctx.exception))
            self.assertIsNone(ctx.exception.__cause__)

    def test_unknown_fields_are_ignored(self) -> None:
        token = parse_answer(
            _Token, GoogleAnswer(200, b'{"access_token":"t","expires_in":1,"new":true}'),
        )
        self.assertEqual(token.expires_in, 1)


class TestApiError(unittest.TestCase):
    def _error(self, response: httpx.Response) -> type[Exception] | None:
        error = api_error(GoogleAnswer(response.status_code, response.content))
        if error is None:
            return None
        self.assertNotIn("quote", str(error))
        return type(error)

    def test_what_each_refusal_means(self) -> None:
        disabled = httpx.Response(403, json={"error": {
            "code": 403, "status": "PERMISSION_DENIED",
            "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                         "reason": "SERVICE_DISABLED"}],
        }})
        cases: list[tuple[httpx.Response, type[Exception] | None]] = [
            (drive_error(401, "authError"), AccessTokenRefusedError),
            (sheets_error(401, "UNAUTHENTICATED"), AccessTokenRefusedError),
            (drive_error(404, "notFound"), None),
            (sheets_error(404, "NOT_FOUND"), None),
            (sheets_error(403, "PERMISSION_DENIED"), None),
            (drive_error(403, "userRateLimitExceeded"), GoogleTooManyRequestsError),
            (drive_error(403, "rateLimitExceeded"), GoogleTooManyRequestsError),
            (sheets_error(429, "RESOURCE_EXHAUSTED"), GoogleTooManyRequestsError),
            (drive_error(403, "accessNotConfigured"), GoogleClientRefusedError),
            (disabled, GoogleClientRefusedError),
            (drive_error(500, "backendError"), GoogleUnavailableError),
            (httpx.Response(502, content=b"<html>quote</html>"), GoogleUnavailableError),
            (httpx.Response(302), GoogleUnavailableError),
        ]
        for response, expected in cases:
            with self.subTest(status=response.status_code, body=response.text[:120]):
                self.assertIs(self._error(response), expected)

    def test_a_reason_that_is_not_known_is_not_repeated(self) -> None:
        response = drive_error(500, "quote-of-something")
        self.assertIs(self._error(response), GoogleUnavailableError)
