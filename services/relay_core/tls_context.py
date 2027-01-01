"""The TLS settings every webhook send and every request to Google shares.

Building them reads the whole list of trusted authorities, which takes far
longer than the rest of an HTTP client. They hold nothing about a
destination, so one is built and every client is given it. No connection is
shared: each send opens its own and closes it.
"""

import functools
import ssl

import httpx


@functools.cache
def get_tls_context() -> ssl.SSLContext:
    """Return the TLS context of this process, built on the first call.

    The one that ``httpx`` builds for a client by itself. Any thread can use
    it. Do not change it: a change would reach every destination.
    """
    return httpx.create_ssl_context()
