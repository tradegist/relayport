"""One POST to the receiver of a webhook, with a limit on its time and on what is read.

The receiver belongs to whoever set the notifier up, so what it does is
hostile input. It can accept the connection and never answer, send its
answer one byte at a time, or answer with more than the relay has memory
for. So:

* **One deadline covers the whole exchange**: looking the name up, every
  address it has, the TLS handshake, the request, the status line, the
  headers and the body. A limit per read would not do: each byte that
  arrives in time renews it.
* **The body of an answer is read only when the status is an error**, and
  then at most ``MAX_ERROR_BODY_BYTES`` of it, as it comes: nothing is
  decompressed, so a small answer cannot become a large one.

The request runs on an event loop of its own, in the calling thread, because
only there can a wait be ended from outside at any point: a thread that is
blocked in a read cannot be stopped. ``post_to_receiver`` blocks like any
other send, and must be called from a worker thread, never from a thread
whose event loop is running.
"""

import asyncio
import base64
import socket
import ssl
from collections.abc import Mapping
from dataclasses import dataclass

import aiohttp
import httpx
import yarl

from relay_core.tls_context import get_tls_context

# Everything, from the look-up of the name to the last byte that is read.
EXCHANGE_LIMIT_S = 40.0
# Of which: until a connection is open, whatever the number of addresses.
CONNECT_LIMIT_S = 10.0
# What an error answer may hold of use is its first lines.
MAX_ERROR_BODY_BYTES = 64 * 1024


class ReceiverError(Exception):
    """The exchange ended without an answer. The message never holds the address."""


class ConnectError(ReceiverError):
    """No connection could be opened: the name, the address or TLS failed."""


class ConnectTimeoutError(ReceiverError):
    """No connection was open after ``CONNECT_LIMIT_S``."""


class ExchangeTimeoutError(ReceiverError):
    """The exchange was not over after its time. The request may have arrived."""


class BrokenConnectionError(ReceiverError):
    """The connection ended, or what came was not HTTP. The request may have arrived."""


@dataclass(frozen=True, slots=True)
class ReceiverAnswer:
    """The status of an answer, and of an error answer the start of its body."""

    status: int
    reason_phrase: str
    # Names in lower case.
    headers: Mapping[str, str]
    # Empty for a 2xx. As it came: never decompressed.
    body: bytes
    # The answer held more than ``MAX_ERROR_BODY_BYTES``.
    is_body_cut: bool

    @property
    def is_success(self) -> bool:
        return 200 <= self.status < 300


def post_to_receiver(
    url: str,
    *,
    body: bytes,
    headers: Mapping[str, str],
    limit_s: float = EXCHANGE_LIMIT_S,
    connect_limit_s: float = CONNECT_LIMIT_S,
) -> ReceiverAnswer:
    """POST *body* to *url* and return the answer, whatever its status. Blocking.

    Redirects are not followed, no proxy is used and no cookie is kept.

    Raises:
        ReceiverError: When no answer came within *limit_s*. Its subclass
            says how far the exchange got.
        RuntimeError: When the calling thread runs an event loop.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("A webhook is sent from a worker thread, not from the event loop")
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(
            _post(url, body=body, headers=headers, limit_s=limit_s, connect_limit_s=connect_limit_s),
        )
    finally:
        # Not ``asyncio.run``: it waits for the thread that looks a name up,
        # which can outlast the deadline. ``close`` leaves it to end by itself.
        loop.close()


def _read_address(url: str) -> httpx.URL:
    """Return *url* as ``httpx`` reads it.

    Raises:
        httpx.InvalidURL: With a text of our own. That of ``httpx`` quotes what it
            could not read: of ``http://user:pass/word@host``, where the ``/``
            should be ``%2F``, it takes ``pass`` for the port and quotes it.
    """
    try:
        return httpx.URL(url)
    except httpx.InvalidURL:
        raise httpx.InvalidURL(
            "The webhook address is not a valid URL: check its host and its port, and "
            "write special characters in its user and password as %XX (a slash is %2F)"
        ) from None


def to_request_url(url: str) -> yarl.URL:
    """Return *url* as it is written in the request.

    The settings of a webhook check an address with ``httpx``, so its reading
    of the address is the one that counts: a receiver that signs its address
    must get the path and the query byte for byte. Without the user and the
    password: a request holds them in a header (``_basic_authorization``).
    """
    return yarl.URL(str(_read_address(url)), encoded=True).with_user(None)


def _basic_authorization(url: str) -> str | None:
    """Return the ``Authorization`` header for the user and the password in *url*.

    ``None`` when it holds neither. Written here and not by ``aiohttp``, which
    encodes them as Latin-1 and raises for what that cannot hold.
    """
    address = _read_address(url)
    if not (address.username or address.password):
        return None
    credentials = f"{address.username}:{address.password}".encode()
    return f"Basic {base64.b64encode(credentials).decode('ascii')}"


def _replace_invalid_utf8(text: str) -> str:
    """Return *text* of an answer's head with U+FFFD for each byte that is not UTF-8.

    ``aiohttp`` decodes such a byte to a character that no codec writes, and
    the text goes into errors, logs and alert emails.
    """
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


async def _post(
    url: str,
    *,
    body: bytes,
    headers: Mapping[str, str],
    limit_s: float,
    connect_limit_s: float,
) -> ReceiverAnswer:
    request_headers = dict(headers)
    authorization = _basic_authorization(url)
    if authorization is not None:
        # The address wins over a header of that name: a request has one of them.
        request_headers = {
            name: value for name, value in headers.items() if name.lower() != "authorization"
        }
        request_headers["Authorization"] = authorization
    # The body is read as it comes, so ask for one that needs no decompression.
    if not any(name.lower() == "accept-encoding" for name in request_headers):
        request_headers["Accept-Encoding"] = "identity"
    connector = aiohttp.TCPConnector(
        ssl=get_tls_context(),
        # A connection of its own for every send, closed after it.
        force_close=True,
        use_dns_cache=False,
    )
    session = aiohttp.ClientSession(
        connector=connector,
        timeout=aiohttp.ClientTimeout(total=None, connect=connect_limit_s),
        auto_decompress=False,
        cookie_jar=aiohttp.DummyCookieJar(),
    )
    try:
        async with asyncio.timeout(limit_s):
            async with session.post(
                to_request_url(url), data=body, headers=request_headers, allow_redirects=False,
            ) as response:
                error_body, is_body_cut = b"", False
                if not 200 <= response.status < 300:
                    error_body, is_body_cut = await _read_start_of_body(response)
                return ReceiverAnswer(
                    status=response.status,
                    reason_phrase=_replace_invalid_utf8(response.reason or ""),
                    headers={
                        name.lower(): _replace_invalid_utf8(value)
                        for name, value in response.headers.items()
                    },
                    body=error_body,
                    is_body_cut=is_body_cut,
                )
    except aiohttp.ConnectionTimeoutError:
        raise ConnectTimeoutError("no connection in time") from None
    except TimeoutError:
        raise ExchangeTimeoutError("no answer in time") from None
    except (aiohttp.ClientConnectorError, ssl.SSLError, socket.gaierror) as exc:
        # The type only: the message of such an error names the host.
        raise ConnectError(f"no connection ({type(exc).__name__})") from None
    except (aiohttp.ClientError, OSError) as exc:
        raise BrokenConnectionError(f"the connection broke ({type(exc).__name__})") from None
    finally:
        await session.close()


async def _read_start_of_body(response: aiohttp.ClientResponse) -> tuple[bytes, bool]:
    """Return at most ``MAX_ERROR_BODY_BYTES`` of the body, and whether there was more."""
    body = bytearray()
    while len(body) <= MAX_ERROR_BODY_BYTES:
        chunk = await response.content.read(MAX_ERROR_BODY_BYTES + 1 - len(body))
        if not chunk:
            return bytes(body), False
        body += chunk
    return bytes(body[:MAX_ERROR_BODY_BYTES]), True
