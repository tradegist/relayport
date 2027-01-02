"""Text that came with a request, as bytes to compare or to hash."""


def encode_request_text(text: str) -> bytes:
    """Return *text* as bytes, whatever it holds. Never raises.

    A header can hold a byte that is not UTF-8. aiohttp then gives text with a
    character that a plain ``encode()`` refuses, and the request ends as a 500
    with a traceback in the log, for anyone who sends one. So a token, a cookie
    or a path of a request is encoded here before it is compared or hashed.
    Two different texts never give the same bytes.
    """
    return text.encode("utf-8", "surrogatepass")
