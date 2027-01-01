"""One request to Google, and what its answer means.

Each request has a deadline for the whole exchange and a limit on the size
of the answer: a spreadsheet can be made by anyone, and its description is
as long as its author wants.

A request that fails says how far it got, because a write that may have
reached Google must not be repeated without end: ``GoogleNotReachedError``,
``GoogleNoAnswerError`` or ``GoogleAnswerCutOffError``.
"""

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from relay_core.tls_context import get_tls_context

from .errors import (
    AccessTokenRefusedError,
    GoogleAnswerCutOffError,
    GoogleClientRefusedError,
    GoogleError,
    GoogleNoAnswerError,
    GoogleNotReachedError,
    GoogleTooManyRequestsError,
    GoogleUnavailableError,
)

_CONNECT_TIMEOUT_S = 5.0
# For one request as a whole: a read timeout alone lets a slow answer go on.
DEADLINE_S = 20.0
MAX_ANSWER_BYTES = 2 * 1024 * 1024

# Google's reasons that concern the project, not the user or the file.
_PROJECT_REASONS = frozenset({"accessNotConfigured", "SERVICE_DISABLED", "projectNotLinked"})
# A quota error is a 403 in Drive and a 429 in Sheets.
_QUOTA_REASONS = frozenset({
    "rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "quotaExceeded",
    "RATE_LIMIT_EXCEEDED",
})
_FILE_REASONS = frozenset({
    "notFound", "appNotAuthorizedToFile", "insufficientFilePermissions", "forbidden",
})
_KNOWN_REASONS = _PROJECT_REASONS | _QUOTA_REASONS | _FILE_REASONS | {"authError"}


@dataclass(frozen=True, slots=True)
class GoogleAnswer:
    status: int
    body: bytes = field(repr=False)

    @property
    def is_success(self) -> bool:
        return 200 <= self.status < 300


class GoogleModel(BaseModel):
    """Base of the models Google's answers are read with.

    Fields that are not listed are ignored: Google adds some. An error of
    validation never quotes the answer, which can hold a token.
    """

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True, frozen=True)


_ModelT = TypeVar("_ModelT", bound=GoogleModel)


class _ErrorItem(GoogleModel):
    reason: str = ""


class _ApiErrorBody(GoogleModel):
    # Drive lists its reasons in ``errors``, Sheets in ``details``.
    errors: list[_ErrorItem] = Field(default_factory=list)
    details: list[_ErrorItem] = Field(default_factory=list)


class _ApiError(GoogleModel):
    error: _ApiErrorBody


def _build_timeout(deadline_s: float) -> httpx.Timeout:
    """Share *deadline_s* between opening the connection and waiting for the answer."""
    connect_s = min(_CONNECT_TIMEOUT_S, deadline_s / 2)
    return httpx.Timeout(deadline_s - connect_s, connect=connect_s)


def _open_client() -> httpx.Client:
    """Open the client of one request. Tests replace it with a fake Google."""
    return httpx.Client(
        timeout=_build_timeout(DEADLINE_S), follow_redirects=False, verify=get_tls_context(),
    )


def send_to_google(
    method: str,
    url: str,
    *,
    access_token: str | None = None,
    params: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
    json_body: Mapping[str, object] | None = None,
    deadline_s: float = DEADLINE_S,
) -> GoogleAnswer:
    """Send one request and return the answer, whatever its status.

    The body is *form* or *json_body*, or nothing. Blocking.

    Raises:
        GoogleNotReachedError: When no connection could be opened.
        GoogleNoAnswerError: When the request was sent and no answer came in time.
        GoogleAnswerCutOffError: When the status came, and not the whole answer.
        ValueError: When *json_body* holds a number that JSON has not (NaN,
            infinity). Nothing was sent.
    """
    headers = {} if access_token is None else {"Authorization": f"Bearer {access_token}"}
    content: bytes | None = None
    if json_body is not None:
        content = json.dumps(json_body, allow_nan=False).encode()
        headers["Content-Type"] = "application/json"
    deadline = time.monotonic() + deadline_s
    status: int | None = None
    body = bytearray()
    try:
        with _open_client() as client, client.stream(
            method, url, headers=headers, params=params, data=form, content=content,
            timeout=_build_timeout(deadline_s),
        ) as response:
            status = response.status_code
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_ANSWER_BYTES:
                    raise GoogleAnswerCutOffError("the answer is too large", status=status)
                if time.monotonic() > deadline:
                    raise GoogleAnswerCutOffError("the answer took too long", status=status)
            return GoogleAnswer(status, bytes(body))
    except httpx.HTTPError as exc:
        # The type only: the message can hold the address, with a file id.
        description = f"no answer ({type(exc).__name__})"
        if status is not None:
            raise GoogleAnswerCutOffError(description, status=status) from None
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
            raise GoogleNotReachedError(description) from None
        raise GoogleNoAnswerError(description) from None


def parse_answer(model: type[_ModelT], answer: GoogleAnswer) -> _ModelT:
    """Read a successful answer.

    Raises:
        GoogleUnavailableError: When it does not have the expected form.
    """
    try:
        return model.model_validate_json(answer.body)
    except ValidationError:
        raise GoogleUnavailableError(
            f"HTTP {answer.status} with an answer in another form than expected",
        ) from None


def api_error(answer: GoogleAnswer) -> GoogleError | None:
    """Return what a refusal of Drive or Sheets means, whatever was asked.

    None when it concerns the file: the caller knows what to tell the user.
    """
    try:
        error = _ApiError.model_validate_json(answer.body).error
        reasons = {item.reason for item in (*error.errors, *error.details)}
    except ValidationError:
        reasons = set()
    # Other reasons are not repeated: they are Google's text.
    known = sorted(reasons & _KNOWN_REASONS)
    description = f"HTTP {answer.status} {', '.join(known)}".rstrip()
    if reasons & _PROJECT_REASONS:
        return GoogleClientRefusedError(description)
    if answer.status == 401:
        return AccessTokenRefusedError(description)
    if answer.status == 429 or reasons & _QUOTA_REASONS:
        return GoogleTooManyRequestsError(description)
    if answer.status in (403, 404):
        return None
    return GoogleUnavailableError(description)
