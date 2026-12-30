"""A fake Google for the tests of everything that calls it.

Named ``test_*`` so that it stays out of the Docker image like every other
test file. It holds no tests.

It keeps state (accounts, files, codes, tokens) and answers at Google's own
addresses, behind ``httpx.MockTransport``. Its answers have the form that
Google gave when ``scripts/google_sign_in_check.py`` was run by hand on
2026-12-28 and 2026-12-30; ``test_fake_google.py`` lists what was recorded. The
list of files was not: its answer has the form of Google's reference.
"""

import json
import re
import secrets
import unittest
import unittest.mock
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit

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
    # The rows of each sheet from top to bottom, by sheet id. A cell is what
    # ``userEnteredValue`` holds, ``{}`` for an empty one.
    rows: defaultdict[int, list[list[_Json]]] = field(
        default_factory=lambda: defaultdict(list),
    )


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


def sheets_error(
    status: int, code: str, message: str = "A message of Google that can quote an id",
) -> httpx.Response:
    return httpx.Response(status, json={"error": {
        "code": status, "message": message, "status": code,
    }})


class _InvalidRequestError(Exception):
    """The body of a write is not one the Sheets API takes."""


def _read_object(
    value: object, *, required: AbstractSet[str], optional: AbstractSet[str] = frozenset(),
) -> _Json:
    """Return *value* if it is an object with these fields and no other."""
    if not isinstance(value, dict) or not required <= set(value) <= required | optional:
        raise _InvalidRequestError("Invalid JSON payload received")
    return value


def _read_list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise _InvalidRequestError("Invalid JSON payload received")
    return value


_VALUE_TYPES: dict[str, tuple[type, ...]] = {
    "stringValue": (str,), "numberValue": (int, float), "boolValue": (bool,),
    "formulaValue": (str,),
}


def _read_cell(value: object) -> _Json:
    cell = _read_object(value, required=set(), optional={"userEnteredValue"})
    if "userEnteredValue" not in cell:
        return {}
    entered = _read_object(cell["userEnteredValue"], required=set(), optional=set(_VALUE_TYPES))
    if len(entered) != 1:
        raise _InvalidRequestError("A cell holds one value")
    ((kind, content),) = entered.items()
    is_wrong_bool = isinstance(content, bool) and kind != "boolValue"
    if is_wrong_bool or not isinstance(content, _VALUE_TYPES[kind]):
        raise _InvalidRequestError("Invalid value")
    return entered


def _read_json(request: httpx.Request) -> object:
    if request.headers.get("Content-Type") != "application/json":
        raise _InvalidRequestError("Invalid JSON payload received")
    content: object = json.loads(request.content, parse_constant=_refuse_constant)
    return content


def _to_stored_cell(value: object) -> _Json:
    """What a cell holds after ``values.append`` with ``RAW``: no text is read as a formula."""
    if value is None or value == "":
        return {}
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    if isinstance(value, (int, float)):
        return {"numberValue": value}
    raise _InvalidRequestError("Invalid values")


def _refuse_constant(name: str) -> object:
    raise _InvalidRequestError(f"{name} is not JSON")


class FakeGoogle:
    def __init__(self) -> None:
        self.accounts: dict[str, FakeAccount] = {}
        # Every token that works, with its account.
        self.refresh_tokens: dict[str, FakeAccount] = {}
        self.access_tokens: dict[str, FakeAccount] = {}
        self._codes: dict[str, _IssuedCode] = {}
        # Everything secret that was given out, to look for in logs.
        self.issued_secrets: list[str] = []
        self.files_per_page = 100
        # How many requests each endpoint received.
        self.calls: Counter[str] = Counter()
        self.revoked: list[str] = []
        # Called before an endpoint answers. It can wait, raise what a
        # network error raises, or return an answer to give instead.
        self.before: dict[str, Callable[[], httpx.Response | None]] = {}
        # The same, once the endpoint has done what it was asked: an error
        # raised here is an answer that got lost.
        self.after: dict[str, Callable[[], httpx.Response | None]] = {}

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
        file_id: str | None = None, offered_file_ids: Sequence[str] = (),
        is_scope_ticked: bool = True,
    ) -> GoogleReturn:
        """Do what a person does on Google's pages, from the sign-in *address*.

        They pick *file_id* among all their files, or *offered_file_ids* where
        the window offers some files only.
        """
        url = urlsplit(address)
        if f"{url.scheme}://{url.netloc}{url.path}" != AUTHORIZATION_URL:
            raise AssertionError("not Google's sign-in page")
        asked = {name: values[0] for name, values in parse_qs(url.query).items()}
        if asked["client_id"] != CLIENT.client_id or asked["code_challenge_method"] != "S256":
            raise AssertionError("Google would refuse this sign-in")
        if file_id is not None:
            if asked.get("trigger_onepick") != "true":
                raise AssertionError("this sign-in has no file picker")
            if "file_ids" in asked:
                raise AssertionError("this sign-in offers some files only")
            account.picked.add(file_id)
        if offered_file_ids:
            offered = asked.get("file_ids", "").split(",")
            if asked.get("trigger_onepick") != "true" or not set(offered_file_ids) <= set(offered):
                raise AssertionError("this sign-in does not offer these files")
            if len(offered_file_ids) > 1 and asked.get("allow_multiple") != "true":
                raise AssertionError("this sign-in takes one file only")
            account.picked.update(offered_file_ids)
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
        if replacement is not None:
            return replacement
        given = answer()
        after = self.after.get(endpoint)
        replacement = None if after is None else after()
        return given if replacement is None else replacement

    def _route(
        self, request: httpx.Request, url: str,
    ) -> tuple[str, Callable[[], httpx.Response]]:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if (
            request.method == "POST"
            and url.startswith(f"{SHEETS_URL}/") and url.endswith(":batchUpdate")
        ):
            file_id = url.removeprefix(f"{SHEETS_URL}/").removesuffix(":batchUpdate")
            return "append", lambda: self._append(
                token, file_id, lambda file: self._append_cells(file, request),
            )
        values_append = re.fullmatch(
            rf"{re.escape(SHEETS_URL)}/([^/]+)/values/([^/]+):append", url,
        )
        if request.method == "POST" and values_append is not None:
            file_id, a1_range = values_append[1], unquote(values_append[2])
            return "append", lambda: self._append(
                token, file_id, lambda file: self._append_values(file, a1_range, request),
            )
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
        if request.method == "GET":
            if url == f"{DRIVE_URL}/about":
                return "about", lambda: self._about(token)
            if url == f"{DRIVE_URL}/files":
                return "files", lambda: self._files(token, request.url.params)
            if url.startswith(f"{DRIVE_URL}/files/"):
                return "file", lambda: self._file(token, url.rpartition("/")[2])
            if url.startswith(f"{SHEETS_URL}/"):
                return "sheets", lambda: self._sheets(token, url.rpartition("/")[2])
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

    def _files(self, token: str, params: httpx.QueryParams) -> httpx.Response:
        """The files our project was given, in pages of at most ``files_per_page``."""
        account = self.access_tokens.get(token)
        if account is None:
            return drive_error(401, "authError")
        if params["q"] != f"mimeType = '{SPREADSHEET_MIME_TYPE}' and trashed = false":
            raise AssertionError("the fake Google does not know this search")
        if (params["supportsAllDrives"], params["includeItemsFromAllDrives"]) != ("true", "true"):
            raise AssertionError("the files of shared drives would be missing")
        found = [
            file for file in account.files.values()
            if file.id in account.picked and not file.trashed
            and file.mime_type == SPREADSHEET_MIME_TYPE
        ]
        start = int(params.get("pageToken", "0"))
        end = start + min(int(params["pageSize"]), self.files_per_page)
        return httpx.Response(200, json={
            "files": [
                {"id": file.id, "name": file.name, "capabilities": {
                    "canEdit": file.can_edit, "canModifyContent": file.can_modify_content,
                }}
                for file in found[start:end]
            ],
            **({"nextPageToken": str(end)} if end < len(found) else {}),
        })

    def _sheets(self, token: str, file_id: str) -> httpx.Response:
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

    def _append(
        self, token: str, file_id: str, add_rows: Callable[[FakeFile], _Json],
    ) -> httpx.Response:
        """Answer a write. *add_rows* adds all the rows, or raises and adds none."""
        account = self.access_tokens.get(token)
        if account is None:
            return sheets_error(401, "UNAUTHENTICATED")
        file = account.files.get(file_id)
        # A file in the bin is not refused.
        if file is None or file_id not in account.picked:
            return sheets_error(404, "NOT_FOUND")
        if not file.can_edit:
            return sheets_error(403, "PERMISSION_DENIED")
        try:
            return httpx.Response(200, json={"spreadsheetId": file.id, **add_rows(file)})
        except _InvalidRequestError as exc:
            return sheets_error(400, "INVALID_ARGUMENT", str(exc))

    def _append_values(self, file: FakeFile, a1_range: str, request: httpx.Request) -> _Json:
        """``values.append`` on the first column of a sheet, which is named by its title."""
        if dict(request.url.params) != {
            "valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS",
        }:
            raise AssertionError("Google would read text as formulas, or write over cells")
        named = re.fullmatch(r"'((?:[^']|'')+)'!A:A", a1_range)
        title = None if named is None else named[1].replace("''", "'")
        body = _read_object(_read_json(request), required={"values"})
        rows = [
            [_to_stored_cell(value) for value in _read_list(row)]
            for row in _read_list(body["values"])
        ]
        for sheet in file.sheets:
            properties = sheet["properties"]
            if not isinstance(properties, dict):
                raise AssertionError("the test's sheet has another form than Google's")
            if properties["title"] == title:
                sheet_id = properties.get("sheetId", 0)
                break
        else:
            raise _InvalidRequestError(f"Unable to parse range: {a1_range}")
        # What Google answers to this request for a protected sheet was not asked:
        # the same is assumed as for ``appendCells``.
        self._refuse_sheet_without_new_rows(file, sheet_id)
        there = file.rows[sheet_id]
        is_first_column_used = any(row and row[0] for row in there)
        # With nothing in the first column, Google begins at the top of the sheet.
        position = len(there) if is_first_column_used else 0
        there[position:position] = rows
        return {"updates": {}}

    def _append_cells(self, file: FakeFile, request: httpx.Request) -> _Json:
        """One ``appendCells``: below the last cell that holds anything."""
        sheet_id, rows = self._read_append_cells(request)
        self._refuse_sheet_without_new_rows(file, sheet_id)
        file.rows[sheet_id] += rows
        return {"replies": [{}]}

    def _read_append_cells(self, request: httpx.Request) -> tuple[int, list[list[_Json]]]:
        """Read a body that holds one ``appendCells``, as strictly as Google does."""
        body = _read_object(_read_json(request), required={"requests"})
        (only_request,) = _read_list(body["requests"])
        append = _read_object(
            _read_object(only_request, required={"appendCells"})["appendCells"],
            required={"rows", "fields"}, optional={"sheetId"},
        )
        if append["fields"] != "userEnteredValue":
            raise _InvalidRequestError("At least one field must be listed in 'fields'")
        sheet_id = append.get("sheetId", 0)
        if not isinstance(sheet_id, int):
            raise _InvalidRequestError("Invalid value at 'sheetId'")
        return sheet_id, [
            [
                _read_cell(cell)
                for cell in _read_list(_read_object(row, required={"values"})["values"])
            ]
            for row in _read_list(append["rows"])
        ]

    def _refuse_sheet_without_new_rows(self, file: FakeFile, sheet_id: int) -> None:
        for sheet in file.sheets:
            properties, ranges = sheet["properties"], sheet.get("protectedRanges", [])
            if not isinstance(properties, dict) or not isinstance(ranges, list):
                raise AssertionError("the test's sheet has another form than Google's")
            if properties.get("sheetId", 0) != sheet_id:
                continue
            # What Google answers to a write to a sheet that is not a grid (a
            # chart) was not asked. ``check_sheet`` refuses such a sheet as gone,
            # so the write is refused like one to a sheet that is gone.
            if properties.get("sheetType") != "GRID":
                break
            for protected in ranges:
                if (
                    "endRowIndex" not in protected.get("range", {})
                    and not protected.get("warningOnly")
                    and not protected.get("requestingUserCanEdit")
                ):
                    raise _InvalidRequestError(
                        "You are trying to edit a protected cell or object.",
                    )
            return
        raise _InvalidRequestError(f"No grid with id: {sheet_id}")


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
