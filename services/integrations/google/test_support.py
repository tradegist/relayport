"""A fake Google for the tests of everything that calls it.

Named ``test_*`` so that it stays out of the Docker image like every other
test file. It holds no tests.

It keeps state (accounts, files, codes, tokens) and answers at Google's own
addresses, behind ``httpx.MockTransport``. Its answers have the form that
Google gave when ``scripts/google_sign_in_check.py`` was run by hand on
2026-12-28; ``test_fake_google.py`` lists what was recorded.
"""

import json
import secrets
import unittest
import unittest.mock
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

import httpx

from integrations.google import http_client
from integrations.google.drive import DRIVE_URL
from integrations.google.oauth import (
    AUTHORIZATION_URL,
    FILE_SCOPE,
    REVOCATION_URL,
    SPREADSHEET_MIME_TYPE,
    TOKEN_URL,
    build_code_challenge,
)
from integrations.google.settings import GoogleClient
from integrations.google.sheets import SHEETS_URL

CLIENT = GoogleClient(client_id="test-client-id", client_secret="test-client-secret-value")
RETURN_ADDRESS = "https://trade.example.com/console/google/return"

_Json = dict[str, object]


@dataclass
class FakeFile:
    id: str
    name: str = "Trades 2026"
    mime_type: str = SPREADSHEET_MIME_TYPE
    trashed: bool = False
    can_edit: bool = True
    can_modify_content: bool = True
    # As the Sheets API returns them, so without the fields that are false.
    sheets: list[_Json] = field(default_factory=lambda: [
        {"properties": {"sheetId": 0, "title": "Sheet1", "sheetType": "GRID"}},
    ])


@dataclass
class FakeAccount:
    email: str
    permission_id: str
    files: dict[str, FakeFile] = field(default_factory=dict)
    # Ids of the files our project was given.
    picked: set[str] = field(default_factory=set)

    def add_file(self, file_id: str, **properties: object) -> FakeFile:
        file = FakeFile(file_id)
        for name, value in properties.items():
            setattr(file, name, value)
        self.files[file_id] = file
        return file


@dataclass
class _IssuedCode:
    account: FakeAccount
    challenge: str
    return_address: str
    scope: str
    is_used: bool = False


@dataclass(frozen=True)
class GoogleReturn:
    """What Google puts in the address of the return page."""

    state: str
    code: str
    file_id: str | None


def _oauth_error(status: int, error: str, description: str) -> httpx.Response:
    return httpx.Response(status, json={"error": error, "error_description": description})


def drive_error(status: int, reason: str) -> httpx.Response:
    message = "A message of Google that can quote an id"
    return httpx.Response(status, json={"error": {
        "code": status, "message": message,
        "errors": [{"domain": "global", "reason": reason, "message": message}],
    }})


def sheets_error(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {
        "code": status, "message": "A message of Google that can quote an id", "status": code,
    }})


class FakeGoogle:
    def __init__(self) -> None:
        self.accounts: dict[str, FakeAccount] = {}
        # Every token that works, with its account.
        self.refresh_tokens: dict[str, FakeAccount] = {}
        self.access_tokens: dict[str, FakeAccount] = {}
        self._codes: dict[str, _IssuedCode] = {}
        # Everything secret that was given out, to look for in logs.
        self.issued_secrets: list[str] = []
        # How many requests each endpoint received.
        self.calls: Counter[str] = Counter()
        self.revoked: list[str] = []
        # Called before an endpoint answers. It can wait, raise what a
        # network error raises, or return an answer to give instead.
        self.before: dict[str, Callable[[], httpx.Response | None]] = {}

    def add_account(self, email: str, permission_id: str = "") -> FakeAccount:
        account = FakeAccount(email, permission_id or f"permission-{len(self.accounts)}")
        self.accounts[email] = account
        return account

    def answer(self, endpoint: str, response: httpx.Response | Exception) -> None:
        """Give *response* to every request of *endpoint* from now on."""
        def before() -> httpx.Response:
            if isinstance(response, Exception):
                raise response
            return httpx.Response(
                response.status_code, content=response.content, headers=response.headers,
            )
        self.before[endpoint] = before

    def issue_code(
        self, account: FakeAccount, *, challenge: str, return_address: str = RETURN_ADDRESS,
        scope: str = FILE_SCOPE,
    ) -> str:
        code = f"4/code-{secrets.token_hex(12)}"
        self._codes[code] = _IssuedCode(account, challenge, return_address, scope)
        self.issued_secrets.append(code)
        return code

    def issue_code_for_verifier(
        self, account: FakeAccount, verifier: str, *, scope: str = FILE_SCOPE,
    ) -> str:
        return self.issue_code(account, challenge=build_code_challenge(verifier), scope=scope)

    def sign_in(
        self, address: str, account: FakeAccount, *,
        file_id: str | None = None, is_scope_ticked: bool = True,
    ) -> GoogleReturn:
        """Do what a person does on Google's pages, from the sign-in *address*."""
        url = urlsplit(address)
        if f"{url.scheme}://{url.netloc}{url.path}" != AUTHORIZATION_URL:
            raise AssertionError("not Google's sign-in page")
        asked = {name: values[0] for name, values in parse_qs(url.query).items()}
        if asked["client_id"] != CLIENT.client_id or asked["code_challenge_method"] != "S256":
            raise AssertionError("Google would refuse this sign-in")
        if file_id is not None:
            if asked.get("trigger_onepick") != "true":
                raise AssertionError("this sign-in has no file picker")
            account.picked.add(file_id)
        self.issued_secrets.append(asked["state"])
        return GoogleReturn(
            state=asked["state"],
            code=self.issue_code(
                account, challenge=asked["code_challenge"],
                return_address=asked["redirect_uri"],
                scope=FILE_SCOPE if is_scope_ticked else "",
            ),
            file_id=file_id,
        )

    def end_access(self, account: FakeAccount) -> None:
        """Do what a revocation does: end every token of the account."""
        for tokens in (self.refresh_tokens, self.access_tokens):
            for token in [token for token, owner in tokens.items() if owner is account]:
                del tokens[token]

    # Endpoints

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        endpoint, answer = self._route(request, url)
        self.calls[endpoint] += 1
        before = self.before.get(endpoint)
        replacement = None if before is None else before()
        return answer() if replacement is None else replacement

    def _route(
        self, request: httpx.Request, url: str,
    ) -> tuple[str, Callable[[], httpx.Response]]:
        if request.method == "POST":
            form = {
                name: values[0] for name, values in parse_qs(request.content.decode()).items()
            }
            if url == TOKEN_URL and form.get("grant_type") == "authorization_code":
                return "exchange", lambda: self._exchange(form)
            if url == TOKEN_URL and form.get("grant_type") == "refresh_token":
                return "refresh", lambda: self._refresh(form)
            if url == REVOCATION_URL:
                return "revoke", lambda: self._revoke(form["token"])
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if request.method == "GET":
            if url == f"{DRIVE_URL}/about":
                return "about", lambda: self._about(token)
            if url.startswith(f"{DRIVE_URL}/files/"):
                return "file", lambda: self._file(token, url.rpartition("/")[2])
            if url.startswith(f"{SHEETS_URL}/"):
                return "tabs", lambda: self._tabs(token, url.rpartition("/")[2])
        raise AssertionError(f"the fake Google has no {request.method} {url}")

    def _new_access_token(self, account: FakeAccount) -> str:
        token = f"ya29.access-{secrets.token_hex(12)}"
        self.access_tokens[token] = account
        self.issued_secrets.append(token)
        return token

    def _is_our_client(self, form: dict[str, str]) -> bool:
        return (form["client_id"], form["client_secret"]) == (
            CLIENT.client_id, CLIENT.client_secret,
        )

    def _exchange(self, form: dict[str, str]) -> httpx.Response:
        if not self._is_our_client(form):
            return _oauth_error(
                401, "invalid_client", "The provided client secret is invalid.",
            )
        issued = self._codes.get(form["code"])
        if issued is None or issued.is_used or issued.return_address != form["redirect_uri"]:
            return _oauth_error(400, "invalid_grant", "Bad Request")
        # A wrong verifier uses the code up too.
        issued.is_used = True
        if build_code_challenge(form["code_verifier"]) != issued.challenge:
            return _oauth_error(400, "invalid_grant", "Invalid code verifier.")
        refresh_token = f"1//refresh-{secrets.token_hex(12)}"
        self.refresh_tokens[refresh_token] = issued.account
        self.issued_secrets.append(refresh_token)
        return httpx.Response(200, json={
            "access_token": self._new_access_token(issued.account),
            "expires_in": 3599,
            "refresh_token": refresh_token,
            "refresh_token_expires_in": 604799,
            "scope": issued.scope,
            "token_type": "Bearer",
        })

    def _refresh(self, form: dict[str, str]) -> httpx.Response:
        if not self._is_our_client(form):
            return _oauth_error(
                401, "invalid_client", "The provided client secret is invalid.",
            )
        account = self.refresh_tokens.get(form["refresh_token"])
        if account is None:
            return _oauth_error(
                400, "invalid_grant", "Token has been expired or revoked.",
            )
        return httpx.Response(200, json={
            "access_token": self._new_access_token(account),
            "expires_in": 3599,
            "scope": FILE_SCOPE,
            "token_type": "Bearer",
        })

    def _revoke(self, token: str) -> httpx.Response:
        account = self.refresh_tokens.get(token) or self.access_tokens.get(token)
        if account is None:
            return _oauth_error(400, "invalid_token", "Token expired or revoked")
        self.revoked.append(account.email)
        self.end_access(account)
        return httpx.Response(200, json={})

    def _about(self, token: str) -> httpx.Response:
        account = self.access_tokens.get(token)
        if account is None:
            return drive_error(401, "authError")
        return httpx.Response(200, json={"user": {
            "permissionId": account.permission_id, "emailAddress": account.email,
        }})

    def _file(self, token: str, file_id: str) -> httpx.Response:
        account = self.access_tokens.get(token)
        if account is None:
            return drive_error(401, "authError")
        file = account.files.get(file_id)
        if file is None or file_id not in account.picked:
            return drive_error(404, "notFound")
        return httpx.Response(200, json={
            "id": file.id, "name": file.name, "mimeType": file.mime_type,
            "trashed": file.trashed,
            "capabilities": {
                "canEdit": file.can_edit, "canModifyContent": file.can_modify_content,
            },
        })

    def _tabs(self, token: str, file_id: str) -> httpx.Response:
        account = self.access_tokens.get(token)
        if account is None:
            return sheets_error(401, "UNAUTHENTICATED")
        file = account.files.get(file_id)
        if (
            file is None or file_id not in account.picked
            or file.mime_type != SPREADSHEET_MIME_TYPE
        ):
            return sheets_error(404, "NOT_FOUND")
        return httpx.Response(200, content=json.dumps({"sheets": file.sheets}))


@contextmanager
def use_fake_google(google: FakeGoogle) -> Iterator[None]:
    """Send every request for Google to *google*."""
    def open_client() -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(google.handle), follow_redirects=False,
        )

    with unittest.mock.patch.object(http_client, "_open_client", open_client):
        yield


class FakeGoogleTestCase(unittest.TestCase):
    """A test whose Google is a fake one, ``self.google``."""

    def setUp(self) -> None:
        super().setUp()
        self.google = FakeGoogle()
        fake = use_fake_google(self.google)
        fake.__enter__()
        self.addCleanup(fake.__exit__, None, None, None)
