"""Signing in with Google: the address the user is sent to, and tokens.

The authorization code flow of a web server, with PKCE, and with Google's
file picker inside the sign-in (``trigger_onepick``).
"""

import base64
import hashlib
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass, field

from pydantic import ValidationError

from .errors import (
    GoogleClientRefusedError,
    GoogleError,
    GoogleUnavailableError,
    GrantRefusedError,
    ScopeNotGrantedError,
)
from .http_client import DEADLINE_S, GoogleAnswer, GoogleModel, parse_answer, send_to_google
from .settings import GoogleClient

AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOCATION_URL = "https://oauth2.googleapis.com/revoke"

# Only the files the user picks.
FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
SPREADSHEET_MIME_TYPE = "application/vnd.google-apps.spreadsheet"

# The errors of the token endpoint that concern the client or its settings.
_CLIENT_ERRORS = frozenset({
    "invalid_client", "deleted_client", "disabled_client", "unauthorized_client",
    "redirect_uri_mismatch",
})


@dataclass(frozen=True, slots=True)
class AccessToken:
    value: str = field(repr=False)
    expires_in_s: int


@dataclass(frozen=True, slots=True)
class SignInTokens:
    """What Google gives for the code of a sign-in."""

    access_token: AccessToken
    refresh_token: str = field(repr=False)


class _TokenAnswer(GoogleModel):
    access_token: str
    expires_in: int


class _SignInAnswer(_TokenAnswer):
    refresh_token: str
    # Space-separated.
    scope: str = ""


class _TokenError(GoogleModel):
    error: str


def build_code_challenge(verifier: str) -> str:
    """Return the ``S256`` challenge of a PKCE verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_sign_in_address(
    client: GoogleClient,
    *,
    return_address: str,
    state: str,
    code_challenge: str,
    has_file_picker: bool,
    offered_file_ids: Sequence[str] = (),
    email: str | None,
) -> str:
    """Return the address of Google's sign-in page.

    With *offered_file_ids* the picker shows these files only, and lets the
    user pick several. *email* preselects an account. It is only a hint: the user can still
    sign in with another one.
    """
    parameters = {
        "client_id": client.client_id,
        "redirect_uri": return_address,
        "response_type": "code",
        "scope": FILE_SCOPE,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        # Both are needed to get a refresh token every time.
        "access_type": "offline",
        "prompt": "consent",
    }
    if has_file_picker:
        parameters["trigger_onepick"] = "true"
        if offered_file_ids:
            parameters |= {"file_ids": ",".join(offered_file_ids), "allow_multiple": "true"}
        else:
            parameters["mimetypes"] = SPREADSHEET_MIME_TYPE
    if email is not None:
        parameters["login_hint"] = email
    return f"{AUTHORIZATION_URL}?{urllib.parse.urlencode(parameters)}"


def _token_error(answer: GoogleAnswer) -> GoogleError:
    """Return what a refusal of the token endpoint means."""
    try:
        code = _TokenError.model_validate_json(answer.body).error
    except ValidationError:
        code = ""
    if code in _CLIENT_ERRORS:
        return GoogleClientRefusedError(f"HTTP {answer.status} {code}")
    if code == "invalid_grant" and 400 <= answer.status < 500:
        return GrantRefusedError(f"HTTP {answer.status} {code}")
    return GoogleUnavailableError(f"HTTP {answer.status} from the token endpoint")


def exchange_code(
    client: GoogleClient, *, code: str, verifier: str, return_address: str,
) -> SignInTokens:
    """Exchange the code of a sign-in for tokens. A code works once.

    Raises:
        GrantRefusedError: The code or the verifier is refused.
        ScopeNotGrantedError: The user unticked the access to files.
        GoogleClientRefusedError, GoogleUnavailableError: See ``errors``.
    """
    answer = send_to_google("POST", TOKEN_URL, form={
        "client_id": client.client_id,
        "client_secret": client.client_secret,
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": return_address,
    })
    if not answer.is_success:
        raise _token_error(answer)
    tokens = parse_answer(_SignInAnswer, answer)
    if FILE_SCOPE not in tokens.scope.split():
        raise ScopeNotGrantedError("the sign-in does not give access to files")
    return SignInTokens(
        AccessToken(tokens.access_token, tokens.expires_in), tokens.refresh_token,
    )


def refresh_access_token(
    client: GoogleClient, refresh_token: str, *, deadline_s: float = DEADLINE_S,
) -> AccessToken:
    """Get a new access token.

    Raises:
        GrantRefusedError: The refresh token no longer works.
        GoogleClientRefusedError, GoogleUnavailableError: See ``errors``.
    """
    answer = send_to_google("POST", TOKEN_URL, form={
        "client_id": client.client_id,
        "client_secret": client.client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }, deadline_s=deadline_s)
    if not answer.is_success:
        raise _token_error(answer)
    token = parse_answer(_TokenAnswer, answer)
    return AccessToken(token.access_token, token.expires_in)


def revoke_grant(refresh_token: str) -> None:
    """End every token our project holds for the Google account of *refresh_token*.

    A token that Google no longer knows counts as revoked.

    Raises:
        GoogleUnavailableError: When Google did not do it.
    """
    answer = send_to_google("POST", REVOCATION_URL, form={"token": refresh_token})
    if not answer.is_success and answer.status != 400:
        raise GoogleUnavailableError(f"HTTP {answer.status} from the revocation endpoint")
