"""The access log of the API with the web console on.

Google sends a browser back to the console with a code in the address, and
the browser can repeat that address as the referrer of its next request. A
log line therefore holds the path only: no query, and no header.
"""

from aiohttp.abc import AbstractAccessLogger
from aiohttp.web import BaseRequest, StreamResponse


class PathOnlyAccessLogger(AbstractAccessLogger):
    """Logs the method, the path, the status, the size and the time of a request."""

    def log(self, request: BaseRequest, response: StreamResponse, time: float) -> None:
        self.logger.info(
            "%s %s %d %d %.3fs",
            # ``raw_path`` without its query: a path that was sent encoded stays so.
            request.method, request.raw_path.partition("?")[0], response.status,
            response.body_length, time,
        )
