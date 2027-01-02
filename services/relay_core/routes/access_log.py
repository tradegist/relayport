"""The access log of the API with the web console on.

Google sends a browser back to the console with a code in the address, and
the browser can repeat that address as the referrer of its next request. A
log line therefore holds the path only: no query, and no header. The path is
cut, because whoever sends a request chooses its length.
"""

from aiohttp.abc import AbstractAccessLogger
from aiohttp.web import BaseRequest, StreamResponse

from relay_core.request_path import describe_request_path


class PathOnlyAccessLogger(AbstractAccessLogger):
    """Logs the method, the path, the status, the size and the time of a request."""

    def log(self, request: BaseRequest, response: StreamResponse, time: float) -> None:
        self.logger.info(
            "%s %s %d %d %.3fs",
            request.method, describe_request_path(request), response.status,
            response.body_length, time,
        )
