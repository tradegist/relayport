"""What every console route handler is built with.

The path prefix, the JSON error body, ``ApiError`` with ``json_errors`` (the
top-level try/except of a handler), ``no_store``, the ``429`` of a limit,
request-body parsing and JSON responses.
Every feature's ``routes`` module imports from here; this module imports
none of them.
"""

import functools
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TypeVar

from aiohttp import web
from pydantic import BaseModel, ValidationError

from relay_core.request_path import describe_request_path

from .attempt_limit import AttemptLimit
from .models import ConsoleErrorResponse

log = logging.getLogger("console.api")

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

CONSOLE_PREFIX = "/console"

# Every console API route is registered under this prefix, and the middleware
# uses the same constant to decide what needs a session — never hardcode it.
CONSOLE_API_PREFIX = f"{CONSOLE_PREFIX}/api"


def error_response(
    status: int,
    message: str,
    *,
    fields: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> web.Response:
    """Build the structured JSON body every non-2xx console response uses."""
    body = ConsoleErrorResponse(error=message, fields=fields)
    return web.json_response(
        body.model_dump(exclude_none=True), status=status, headers=headers,
    )


_ModelT = TypeVar("_ModelT", bound=BaseModel)

# Pydantic prefixes messages raised from validators with this.
_VALUE_ERROR_PREFIX = "Value error, "


class ApiError(Exception):
    """Raised by a handler to return a structured, non-2xx JSON response."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        fields: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.fields = fields
        self.headers = headers


def json_errors(handler: Handler) -> Handler:
    """Top-level error mapping for a handler.

    ``ApiError`` becomes its JSON response. Anything else is logged in
    full server-side and answered with a generic 500 — no traceback, path
    or class name reaches the caller.
    """

    @functools.wraps(handler)
    async def wrapper(request: web.Request) -> web.StreamResponse:
        try:
            return await handler(request)
        except ApiError as exc:
            return error_response(
                exc.status, exc.message, fields=exc.fields, headers=exc.headers,
            )
        except SystemExit as exc:
            # Env getters raise SystemExit on invalid configuration.
            log.error(
                "Console API %s %s: misconfigured — %s",
                request.method, describe_request_path(request), exc,
            )
            return error_response(500, "Server misconfigured")
        except Exception:
            log.exception(
                "Console API %s %s failed", request.method, describe_request_path(request),
            )
            return error_response(500, "Internal server error")

    return wrapper


def no_store(handler: Handler) -> Handler:
    """Forbid caching what the handler answers, its errors included.

    Goes outside ``json_errors``, for an answer that holds account data.
    """

    @functools.wraps(handler)
    async def wrapper(request: web.Request) -> web.StreamResponse:
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    return wrapper


def enforce_limit(limit: AttemptLimit, key: str, message: str) -> None:
    """Count an attempt of *key*, and refuse it when there were too many.

    Raises:
        ApiError: The ``429``, which says when to try again.
    """
    wait_s = limit.register_attempt(key, time.monotonic())
    if wait_s:
        raise ApiError(429, message, headers={"Retry-After": str(wait_s)})


def _field_errors(
    exc: ValidationError, *, union_key: str | None,
) -> tuple[dict[str, str], list[str]]:
    """Split validation errors into per-field messages and general ones.

    Uses ``include_input=False``: the rejected input can be a secret.
    """
    fields: dict[str, str] = {}
    general: list[str] = []
    for err in exc.errors(include_input=False, include_url=False):
        loc = err["loc"]
        message = err["msg"].removeprefix(_VALUE_ERROR_PREFIX)
        if union_key is not None:
            if err["type"] == "union_tag_not_found":
                loc, message = (union_key,), "Field required"
            elif err["type"] == "union_tag_invalid":
                expected = err["ctx"]["expected_tags"].replace(", ", " or ")
                loc, message = (union_key,), f"Input should be {expected}"
            elif err["type"] == "model_attributes_type":
                message = "Input should be a valid dictionary"
            else:
                # Starts with the member that was chosen ("webhook").
                loc = loc[1:]
        path = ".".join(str(part) for part in loc)
        if path:
            fields.setdefault(path, message)
        else:
            general.append(message)
    return fields, general


def validation_error(exc: ValidationError, *, union_key: str | None = None) -> ApiError:
    """The ``400`` for a request body that does not validate.

    *union_key* is the field that tells the members of a union apart, when
    the body was validated against one. Pydantic then names the member in
    each path (``webhook.settings.url``) and reports a missing or unknown
    member against no field. Both are put back in terms of the body the
    caller sent: ``settings.url``, and an error on *union_key*.
    """
    fields, general = _field_errors(exc, union_key=union_key)
    message = "; ".join(general) if general else "Invalid request"
    return ApiError(400, message, fields=fields or None)


async def read_json(request: web.Request) -> object:
    if not request.can_read_body:
        raise ApiError(400, "Request body is required")
    try:
        return await request.json()
    except Exception:
        raise ApiError(400, "Request body must be valid JSON") from None


def parse_model(model: type[_ModelT], data: object) -> _ModelT:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise validation_error(exc) from None


def json_response(model: BaseModel, status: int = 200) -> web.Response:
    return web.json_response(model.model_dump(mode="json"), status=status)


def to_iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
