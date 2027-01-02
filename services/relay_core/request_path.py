"""The path of a request, as a log line may hold it."""

from aiohttp.web import BaseRequest

# Whoever sends a request chooses how long its path is, and every request
# writes a line.
MAX_LOGGED_PATH_CHARS = 200


def describe_request_path(request: BaseRequest) -> str:
    """Return the path of *request* for a log line: as it was sent, without its query, cut.

    As it was sent, never decoded: a decoded path can hold a line break, and
    would then write a line of its own in the log. Without the query, which
    can hold a code or a token.
    """
    path = request.raw_path.partition("?")[0]
    if len(path) <= MAX_LOGGED_PATH_CHARS:
        return path
    return f"{path[:MAX_LOGGED_PATH_CHARS]}… ({len(path)} characters)"
