"""Asks the real Google what its documentation leaves open, for the Google Sheet notifier.

Run by hand on a developer's machine, with the OAuth client of a development
project. It is not part of the product: no image holds it and nothing imports
it. Why each question matters is in docs/console-plan.md.

    .venv/bin/python scripts/google_sign_in_check.py
    .venv/bin/python scripts/google_sign_in_check.py --only-refused-files
    .venv/bin/python scripts/google_sign_in_check.py --only-free-row
    .venv/bin/python scripts/google_sign_in_check.py --only-kept-cells

It answers:

1. Does PKCE work with the file picker inside the sign-in, and is a wrong
   verifier refused?
2. Can the token append a row to a picked file?
3. After a revoke and a new sign-in, are the earlier files still reachable?
4. What does Google answer for a deleted sheet, a protected sheet and a file it
   refuses?
5. Where does a row land in a sheet that holds a table?
6. Where does it land when the empty rows hold dropdowns, or an ARRAYFORMULA
   that shows nothing there? Only with ``--only-free-row``.
7. Can new rows replace what the sheet holds already? Only with
   ``--only-kept-cells``.

**Its output is safe to share.** Everything goes through ``SafeOutput``, which
withholds a line that holds a credential, the account or a file id. Google's
messages are printed with their ids, addresses, names and quoted parts blanked. It
stores nothing, and asks for the client's id and secret with hidden prompts.

What it changes: sheets whose name starts with ``relayport check`` in the file
you pick, and one spreadsheet of its own. It deletes both. It ends by revoking
the access it was given, which also ends every other grant of that Google
account to the same Google Cloud project. ``--only-free-row`` and
``--only-kept-cells`` are the exceptions: they ask for no file, use a
spreadsheet of their own only, and revoke nothing.
"""

import argparse
import base64
import contextlib
import getpass
import hashlib
import hmac
import http.server
import json
import queue
import re
import secrets
import select
import socket
import sys
import threading
import time
import traceback
import urllib.parse
import warnings
import webbrowser
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOCATION_URL = "https://oauth2.googleapis.com/revoke"
DRIVE_URL = "https://www.googleapis.com/drive/v3"
SHEETS_URL = "https://sheets.googleapis.com/v4/spreadsheets"

CellValue = str | float | bool | None

SCOPE = "https://www.googleapis.com/auth/drive.file"
SPREADSHEET_MIME_TYPE = "application/vnd.google-apps.spreadsheet"

# The address the console will use in development, so that the client needs it
# registered once.
PORT = 5173
RETURN_PATH = "/console/google/return"
REDIRECT_URI = f"http://localhost:{PORT}{RETURN_PATH}"

# The public spreadsheet of Google's own quickstart: a file that exists and
# that the user never picked.
NEVER_PICKED_FILE_ID = "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms"

SIGN_IN_TIMEOUT_S = 5 * 60
REVOCATION_WATCH_S = 40
FILE_FIELDS = (
    "id,mimeType,trashed,ownedByMe,capabilities(canEdit,canModifyContent),owners(displayName)"
)
SHEET_FIELDS = (
    "sheets(properties(sheetId,title,sheetType,hidden),"
    "protectedRanges(range,warningOnly,requestingUserCanEdit))"
)

SHEET_PREFIX = "relayport check"
PROTECTED_SHEET_NAME = "protected"

_HOW_TO_CLEAN_UP = (
    f"If you had signed in: delete any sheet named '{SHEET_PREFIX} …', and remove the app's "
    "access at https://myaccount.google.com/connections"
)

_RETURN_PAGE = """<!doctype html><meta charset="utf-8"><title>RelayPort check</title>
<p id="text">Reading Google's answer…</p>
<script>
const query = new URLSearchParams(location.search);
const fragment = new URLSearchParams(location.hash.slice(1));
const isInQuery = query.has("code") || query.has("error");
history.replaceState(null, "", location.pathname);
fetch("/answer", {
  method: "POST",
  headers: {"X-RelayPort-Check": "1"},
  body: JSON.stringify({
    place: isInQuery ? "query" : "fragment",
    values: Object.fromEntries(isInQuery ? query : fragment),
  }),
}).then(() => {
  document.getElementById("text").textContent = "Done. Go back to the terminal.";
});
</script>
"""


class CheckStoppedError(Exception):
    """The check cannot go on. The message is safe to print."""


# ── Output ───────────────────────────────────────────────────────────


# The words of the names of the people this check meets: no pattern finds those.
_names_to_blank: set[str] = set()


def blank_names_of(person: dict[str, Any]) -> None:
    """Have ``blank_out_identifiers`` blank the name of a user that Google described."""
    name = str(person.get("displayName", ""))
    _names_to_blank.update(word for word in re.split(r"\W+", name) if len(word) >= 2)


def blank_out_identifiers(message: str) -> str:
    """Return one of Google's messages without what could name a file or a person."""
    message = re.sub(r"https?://\S+", "<url>", message)
    message = re.sub(r"\S+@\S+", "<email>", message)
    message = re.sub(r"'[^']*'|\"[^\"]*\"", "<quoted>", message)
    message = re.sub(r"[A-Za-z0-9_-]{20,}", "<id>", message)
    for name in _names_to_blank:
        message = re.sub(rf"\b{re.escape(name)}\b", "<name>", message, flags=re.IGNORECASE)
    return re.sub(r"\d+", "#", message)[:300]


class SafeOutput:
    """Prints lines, and withholds any that holds a value it was told to keep."""

    def __init__(self) -> None:
        self._kept_values: set[str] = set()

    def keep_secret(self, *values: str | None) -> None:
        for value in values:
            # A shorter value would withhold lines by coincidence.
            if value and len(value) >= 6:
                self._kept_values.add(value.lower())
                self._kept_values.add(urllib.parse.quote(value, safe="").lower())

    def line(self, text: str = "") -> None:
        lowered = text.lower()
        if any(value in lowered for value in self._kept_values):
            text = "  [line withheld: it held a value that must not be shared]"
        print(text, flush=True)

    def title(self, text: str) -> None:
        self.line()
        self.line(f"== {text}")

    def result(self, question: str, answer: str) -> None:
        self.line(f"  {question}: {answer}")


OUTPUT = SafeOutput()


def _read_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def describe_answer(response: httpx.Response) -> str:
    """Describe Google's answer: the status and, for an error, its codes and message."""
    if response.is_success:
        return f"HTTP {response.status_code}, accepted"
    body = _read_object(response)
    error = body.get("error")
    parts = [f"HTTP {response.status_code}"]
    if isinstance(error, dict):
        reasons = [
            str(item.get("reason"))
            for key in ("errors", "details")
            for item in error.get(key, [])
            if isinstance(item, dict) and item.get("reason")
        ]
        parts.append(f"status={error.get('status')}")
        parts.append(f"reasons={reasons}")
        parts.append(f"message={blank_out_identifiers(str(error.get('message', '')))!r}")
        parts.append(f"fields={sorted(error)}")
    elif isinstance(error, str):
        parts.append(f"error={blank_out_identifiers(error)}")
        description = str(body.get("error_description", ""))
        parts.append(f"description={blank_out_identifiers(description)!r}")
        parts.append(f"fields={sorted(body)}")
    else:
        kind = response.headers.get("content-type", "no content type").split(";")[0]
        parts.append(f"no error object ({kind})")
    return ", ".join(parts)


# ── The page Google returns to ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class GoogleReturn:
    """What Google added to the return address."""

    # Where it was: "query" or "fragment".
    place: str
    values: dict[str, str] = field(repr=False)


_returns: "queue.Queue[GoogleReturn]" = queue.Queue()


class _ReturnPageHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.partition("?")[0] != RETURN_PATH:
            self.send_error(404)
            return
        self._answer(_RETURN_PAGE.encode(), "text/html; charset=utf-8")

    def do_POST(self) -> None:
        # The header keeps other sites out: a browser asks before sending it
        # across origins, and this server never allows it.
        if self.path != "/answer" or "X-RelayPort-Check" not in self.headers:
            self.send_error(404)
            return
        length = min(int(self.headers.get("Content-Length", "0")), 64 * 1024)
        body = json.loads(self.rfile.read(length))
        _returns.put(GoogleReturn(
            place=str(body["place"]),
            values={str(key): str(value) for key, value in body["values"].items()},
        ))
        self._answer(b"{}", "application/json")

    def _answer(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Log nothing: the request line holds the authorization code."""


class _IPv6Server(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6


@contextlib.contextmanager
def serve_return_page() -> Iterator[None]:
    """Serve the return page on localhost, for both kinds of address."""
    for host in ("127.0.0.1", "::1"):
        with contextlib.suppress(OSError), socket.create_connection((host, PORT), timeout=1):
            raise CheckStoppedError(f"Port {PORT} is in use. Stop `make dev`, then try again")
    servers: list[http.server.ThreadingHTTPServer] = [
        http.server.ThreadingHTTPServer(("127.0.0.1", PORT), _ReturnPageHandler),
    ]
    # A machine without IPv6 needs the first one only.
    with contextlib.suppress(OSError):
        servers.append(_IPv6Server(("::1", PORT), _ReturnPageHandler))
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


# ── Signing in ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class GoogleClient:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class FinishedSignIn:
    """A sign-in that came back with a code, not exchanged yet."""

    code: str = field(repr=False)
    verifier: str = field(repr=False)
    place: str
    picked_file_ids: list[str] = field(repr=False)


@dataclass(frozen=True, slots=True)
class Tokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)


def _wait_for_return(state: str) -> GoogleReturn | None:
    """Wait for Google's answer. None when the user gives up or time runs out."""
    deadline = time.monotonic() + SIGN_IN_TIMEOUT_S
    while time.monotonic() < deadline:
        with contextlib.suppress(queue.Empty):
            answer = _returns.get(timeout=0.2)
            if hmac.compare_digest(
                answer.values.get("state", "").encode(), state.encode(),
            ):
                return answer
            OUTPUT.line("  An answer with another state came in, and was ignored")
        if select.select([sys.stdin], [], [], 0)[0]:
            sys.stdin.readline()
            return None
    return None


def sign_in(
    client: GoogleClient,
    what_to_do: str,
    *,
    picker: dict[str, str] | None,
    login_hint: str | None = None,
    uses_fragment: bool = False,
) -> FinishedSignIn | None:
    """Send the user to Google and wait for the code.

    *picker* holds the parameters of the file picker, None to sign in without
    it. Returns None when no code came back; the reason is printed.
    """
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    OUTPUT.keep_secret(state, verifier)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest(),
    ).decode().rstrip("=")
    parameters = {
        "client_id": client.client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if picker is not None:
        parameters |= {"trigger_onepick": "true", **picker}
    if login_hint:
        parameters["login_hint"] = login_hint
    if uses_fragment:
        parameters["response_mode"] = "fragment"

    OUTPUT.line()
    OUTPUT.line(f"  YOU: {what_to_do}")
    OUTPUT.line("  If Google shows an error page instead, press Enter here.")
    input("  Press Enter to open the browser. ")
    webbrowser.open(f"{AUTHORIZATION_URL}?{urllib.parse.urlencode(parameters)}")

    answer = _wait_for_return(state)
    if answer is None:
        OUTPUT.result("Return from Google", "none (error page, or no answer in time)")
        return None
    OUTPUT.keep_secret(answer.values.get("code"))
    file_ids = [
        file_id for file_id in answer.values.get("picked_file_ids", "").split(",") if file_id
    ]
    OUTPUT.keep_secret(*file_ids)
    OUTPUT.result(
        "Return from Google",
        f"in the {answer.place}, with {sorted(answer.values)}, {len(file_ids)} file(s) picked",
    )
    if "code" not in answer.values:
        OUTPUT.result("No code", blank_out_identifiers(answer.values.get("error", "no reason")))
        return None
    return FinishedSignIn(
        code=answer.values["code"], verifier=verifier, place=answer.place,
        picked_file_ids=file_ids,
    )


class Google:
    """The calls the notifier will make, with one user's token."""

    def __init__(self, http_client: httpx.Client, client: GoogleClient) -> None:
        self._http = http_client
        self.client = client

    # Tokens

    def exchange(self, code: str, verifier: str) -> httpx.Response:
        return self._http.post(TOKEN_URL, data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": REDIRECT_URI,
            "client_id": self.client.client_id,
            "client_secret": self.client.client_secret,
        })

    def refresh(self, refresh_token: str, *, client_secret: str | None = None) -> httpx.Response:
        return self._http.post(TOKEN_URL, data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.client.client_id,
            "client_secret": client_secret or self.client.client_secret,
        })

    def revoke(self, token: str) -> httpx.Response:
        return self._http.post(REVOCATION_URL, data={"token": token})

    # Drive

    def _headers(self, access_token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {access_token}"}

    def get_account(self, access_token: str) -> httpx.Response:
        return self._http.get(
            f"{DRIVE_URL}/about", headers=self._headers(access_token),
            params={"fields": "user(permissionId,emailAddress,displayName)"},
        )

    def get_file(self, access_token: str, file_id: str) -> httpx.Response:
        response = self._http.get(
            f"{DRIVE_URL}/files/{file_id}", headers=self._headers(access_token),
            params={"fields": FILE_FIELDS, "supportsAllDrives": "true"},
        )
        for owner in _read_object(response).get("owners", []):
            blank_names_of(owner)
        return response

    def create_spreadsheet(self, access_token: str) -> httpx.Response:
        return self._http.post(
            f"{DRIVE_URL}/files", headers=self._headers(access_token), params={"fields": "id"},
            json={"name": f"{SHEET_PREFIX} (delete me)", "mimeType": SPREADSHEET_MIME_TYPE},
        )

    def put_in_bin(self, access_token: str, file_id: str) -> httpx.Response:
        return self._http.patch(
            f"{DRIVE_URL}/files/{file_id}", headers=self._headers(access_token),
            json={"trashed": True},
        )

    def delete_file(self, access_token: str, file_id: str) -> httpx.Response:
        return self._http.delete(
            f"{DRIVE_URL}/files/{file_id}", headers=self._headers(access_token),
        )

    # Sheets

    def get_spreadsheet(self, access_token: str, file_id: str, fields: str) -> httpx.Response:
        return self._http.get(
            f"{SHEETS_URL}/{file_id}", headers=self._headers(access_token),
            params={"fields": fields},
        )

    def update_spreadsheet(
        self, access_token: str, file_id: str, requests: list[dict[str, Any]],
    ) -> httpx.Response:
        return self._http.post(
            f"{SHEETS_URL}/{file_id}:batchUpdate", headers=self._headers(access_token),
            json={"requests": requests},
        )

    def append_values(
        self, access_token: str, file_id: str, a1_range: str,
        rows: Sequence[Sequence[CellValue]], *, insert_data_option: str,
    ) -> httpx.Response:
        """Append rows with ``values.append``. A None leaves its cell alone."""
        return self._http.post(
            f"{SHEETS_URL}/{file_id}/values/{urllib.parse.quote(a1_range, safe='')}:append",
            headers=self._headers(access_token),
            params={"valueInputOption": "RAW", "insertDataOption": insert_data_option},
            json={"values": rows},
        )

    def append_row(
        self, access_token: str, file_id: str, sheet_id: int, text: str,
        *, table_id: str | None = None,
    ) -> httpx.Response:
        """Append one row, as the notifier will: by sheet id, or by table id."""
        request: dict[str, Any] = {
            "rows": [_to_row([text, "second cell"])], "fields": "userEnteredValue",
        }
        if table_id is None:
            request["sheetId"] = sheet_id
        else:
            request["tableId"] = table_id
        return self.update_spreadsheet(access_token, file_id, [{"appendCells": request}])


def _to_row(texts: list[str]) -> dict[str, Any]:
    return {"values": [{"userEnteredValue": {"stringValue": text}} for text in texts]}


def read_tokens(response: httpx.Response) -> Tokens | None:
    """Return the tokens of an accepted exchange. Prints what came with them."""
    body = _read_object(response)
    OUTPUT.keep_secret(body.get("access_token"), body.get("refresh_token"))
    if not response.is_success:
        return None
    OUTPUT.result("  fields of the token answer", str(sorted(body)))
    OUTPUT.result("  scope granted", "drive.file" if SCOPE in str(body.get("scope", "")).split()
                  else "NOT drive.file")
    if not body.get("access_token") or not body.get("refresh_token"):
        OUTPUT.result("  tokens", "one of the two is missing")
        return None
    return Tokens(access_token=body["access_token"], refresh_token=body["refresh_token"])


def _describe_file(response: httpx.Response) -> str:
    if not response.is_success:
        return describe_answer(response)
    file = _read_object(response)
    capabilities = file.get("capabilities", {})
    return (
        f"HTTP {response.status_code}, mimeType={file.get('mimeType')}, "
        f"trashed={file.get('trashed')}, ownedByMe={file.get('ownedByMe')}, "
        f"canEdit={capabilities.get('canEdit')}, "
        f"canModifyContent={capabilities.get('canModifyContent')}"
    )


# ── Where a row lands with a table ───────────────────────────────────


@dataclass(frozen=True, slots=True)
class TableLayout:
    """A sheet with one table. Rows and columns count from 0."""

    description: str
    first_column: int
    # Header included.
    row_count: int
    empty_row_count: int
    note_row: int | None = None


_TABLE_LAYOUTS = (
    TableLayout("table that is full", 0, 3, 0),
    TableLayout("table with 2 empty rows", 0, 5, 2),
    TableLayout("full table, a note 4 rows below", 0, 3, 0, note_row=7),
    TableLayout("full table that starts in column C", 2, 3, 0),
)


def _new_sheet_id() -> int:
    return secrets.randbelow(2**30) + 1


def _build_table_sheet(
    layout: TableLayout, sheet_id: int, number: int,
) -> list[dict[str, Any]]:
    """Return the requests that make one sheet with its table."""
    def write(row: int, column: int, rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": row, "columnIndex": column},
            "rows": rows, "fields": "userEnteredValue",
        }}

    filled_count = layout.row_count - layout.empty_row_count
    rows = [_to_row(["First", "Second"])]
    rows += [_to_row([f"old {row}", "old"]) for row in range(1, filled_count)]
    requests = [
        {"addSheet": {"properties": {
            "sheetId": sheet_id, "title": f"{SHEET_PREFIX} table {number}",
        }}},
        write(0, layout.first_column, rows),
        {"addTable": {"table": {
            "name": f"RelayportCheck{number}",
            "range": {
                "sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": layout.row_count,
                "startColumnIndex": layout.first_column,
                "endColumnIndex": layout.first_column + 2,
            },
            "columnProperties": [
                {"columnIndex": 0, "columnName": "First", "columnType": "TEXT"},
                {"columnIndex": 1, "columnName": "Second", "columnType": "TEXT"},
            ],
        }}},
    ]
    if layout.note_row is not None:
        requests.append(write(layout.note_row, 0, [_to_row(["note"])]))
    return requests


def _find_cell(sheet: dict[str, Any], text: str) -> tuple[int, int] | None:
    """Return the row and column of the cell that holds *text*, counted from 1."""
    for block in sheet.get("data", []):
        for row_index, row in enumerate(block.get("rowData", [])):
            for column_index, cell in enumerate(row.get("values", [])):
                if cell.get("formattedValue") == text:
                    return (
                        block.get("startRow", 0) + row_index + 1,
                        block.get("startColumn", 0) + column_index + 1,
                    )
    return None


def check_tables(google: Google, access_token: str, file_id: str) -> list[int]:
    """Append to sheets that hold a table. Returns the ids of the sheets it made."""
    OUTPUT.title("Where a row lands in a sheet that holds a table")
    cases = [
        (layout, uses_table_id, _new_sheet_id())
        for layout in _TABLE_LAYOUTS for uses_table_id in (False, True)
    ]
    requests = [
        request
        for number, (layout, _, sheet_id) in enumerate(cases, start=1)
        for request in _build_table_sheet(layout, sheet_id, number)
    ]
    made = google.update_spreadsheet(access_token, file_id, requests)
    if not made.is_success:
        OUTPUT.result("Making the tables", describe_answer(made))
        return []
    sheet_ids = [sheet_id for _, _, sheet_id in cases]
    table_ids = {
        reply["addTable"]["table"]["range"]["sheetId"]: reply["addTable"]["table"]["tableId"]
        for reply in _read_object(made).get("replies", []) if "addTable" in reply
    }
    appended = {
        sheet_id: google.append_row(
            access_token, file_id, sheet_id, "NEW ROW",
            table_id=table_ids.get(sheet_id) if uses_table_id else None,
        )
        for _, uses_table_id, sheet_id in cases
    }
    read = google.get_spreadsheet(
        access_token, file_id,
        "sheets(properties(sheetId),tables(range),"
        "data(startRow,startColumn,rowData(values(formattedValue))))",
    )
    sheets = {
        sheet["properties"].get("sheetId", 0): sheet
        for sheet in _read_object(read).get("sheets", [])
    }
    for layout, uses_table_id, sheet_id in cases:
        name = f"{layout.description}, by {'table' if uses_table_id else 'sheet'} id"
        if not appended[sheet_id].is_success:
            OUTPUT.result(name, describe_answer(appended[sheet_id]))
            continue
        sheet = sheets.get(sheet_id, {})
        cell = _find_cell(sheet, "NEW ROW")
        tables = sheet.get("tables", [])
        last_row = tables[0]["range"].get("endRowIndex") if tables else "?"
        note = _find_cell(sheet, "note")
        OUTPUT.result(name, (
            f"{f'row {cell[0]}, column {cell[1]}' if cell else 'not found'}; the table ended at "
            f"row {layout.row_count} and now ends at row {last_row}"
            + (f"; the note went from row {(layout.note_row or 0) + 1} to {note[0]}" if note else "")
        ))
    return sheet_ids


# ── Where a row lands when the empty rows are prepared ───────────────


_GRID_ROW_COUNT = 302
# The header is row 1, and the filled rows follow it.
_FILLED_ROW_COUNT = 5
_DROPDOWN_COLUMN = 1
_FORMULA_COLUMN = 3


@dataclass(frozen=True, slots=True)
class PreparedLayout:
    """A sheet with a header, some filled rows and many that look empty."""

    description: str
    has_dropdowns: bool = False
    has_array_formula: bool = False
    # The last filled row has nothing in column A.
    has_gap_in_first_column: bool = False
    filled_row_count: int = _FILLED_ROW_COUNT


_PREPARED_LAYOUTS = (
    PreparedLayout("nothing prepared"),
    PreparedLayout("dropdowns", has_dropdowns=True),
    PreparedLayout("ARRAYFORMULA", has_array_formula=True),
    PreparedLayout("dropdowns and ARRAYFORMULA", has_dropdowns=True, has_array_formula=True),
    PreparedLayout(
        "both, and column A empty in the last row", has_dropdowns=True, has_array_formula=True,
        has_gap_in_first_column=True,
    ),
    PreparedLayout("both, with a header only", has_dropdowns=True, has_array_formula=True,
                   filled_row_count=0),
)


@dataclass(frozen=True, slots=True)
class AppendMethod:
    description: str
    # What follows the sheet's name in the range. None for ``appendCells``.
    range_suffix: str | None
    insert_data_option: str = ""


_APPEND_METHODS = (
    AppendMethod("appendCells (today)", None),
    AppendMethod("values.append on A:A, INSERT_ROWS", "!A:A", "INSERT_ROWS"),
    AppendMethod("values.append on A:A, OVERWRITE", "!A:A", "OVERWRITE"),
    AppendMethod("values.append on the sheet, INSERT_ROWS", "", "INSERT_ROWS"),
)


def _build_prepared_sheet(
    layout: PreparedLayout, sheet_id: int, title: str,
) -> list[dict[str, Any]]:
    """Return the requests that make one sheet."""
    rows = [_to_row(["When", "Op", "Ticker", "Rate", "Text"])]
    for number in range(1, layout.filled_row_count + 1):
        is_gap = layout.has_gap_in_first_column and number == layout.filled_row_count
        rows.append(_to_row([f"old {number}", "buy", "ACME"]))
        if is_gap:
            rows[-1]["values"][0] = {}
    requests: list[dict[str, Any]] = [
        {"addSheet": {"properties": {
            "sheetId": sheet_id, "title": title,
            "gridProperties": {"rowCount": _GRID_ROW_COUNT, "columnCount": 8},
        }}},
        {"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 0},
            "rows": rows, "fields": "userEnteredValue",
        }},
    ]
    if layout.has_dropdowns:
        requests.append({"setDataValidation": {
            "range": {
                "sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": _GRID_ROW_COUNT,
                "startColumnIndex": _DROPDOWN_COLUMN, "endColumnIndex": _DROPDOWN_COLUMN + 1,
            },
            "rule": {"condition": {"type": "ONE_OF_LIST", "values": [
                {"userEnteredValue": "buy"}, {"userEnteredValue": "sell"},
            ]}, "showCustomUi": True},
        }})
    if layout.has_array_formula:
        formula = '=ARRAYFORMULA(IF(C2:C="","",1))'
        requests.append({"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": 1, "columnIndex": _FORMULA_COLUMN},
            "rows": [{"values": [{"userEnteredValue": {"formulaValue": formula}}]}],
            "fields": "userEnteredValue",
        }})
    return requests


def _append_new_row(
    google: Google, access_token: str, file_id: str, method: AppendMethod,
    *, sheet_id: int, title: str, first_cell: str,
) -> httpx.Response:
    # Nothing for the column of the formula, and a text that looks like one.
    row = [first_cell, "sell", "ACME", None, "=1+1"]
    if method.range_suffix is not None:
        return google.append_values(
            access_token, file_id, f"'{title}'{method.range_suffix}", [row],
            insert_data_option=method.insert_data_option,
        )
    cells = [{} if text is None else {"userEnteredValue": {"stringValue": text}} for text in row]
    return google.update_spreadsheet(access_token, file_id, [{"appendCells": {
        "sheetId": sheet_id, "rows": [{"values": cells}], "fields": "userEnteredValue",
    }}])


def _describe_new_rows(sheet: dict[str, Any], layout: PreparedLayout) -> str:
    found = [_find_cell(sheet, text) for text in ("NEW ROW 1", "NEW ROW 2")]
    parts = ["rows " + " and ".join("?" if cell is None else str(cell[0]) for cell in found)]
    first_free_row = layout.filled_row_count + 2
    are_right = [cell and cell[0] for cell in found] == [first_free_row, first_free_row + 1]
    parts.append("RIGHT" if are_right else f"WRONG, row {first_free_row} was free")
    if any(cell is not None and cell[1] != 1 for cell in found):
        parts.append("NOT IN COLUMN A")
    if found[0] is not None:
        row = sheet["data"][0]["rowData"][found[0][0] - 1].get("values", [])
        row += [{}] * (5 - len(row))
        if layout.has_dropdowns:
            has_dropdown = "dataValidation" in row[_DROPDOWN_COLUMN]
            parts.append("dropdown " + ("kept" if has_dropdown else "MISSING"))
        if layout.has_array_formula:
            shown = row[_FORMULA_COLUMN].get("formattedValue", "")
            parts.append("formula " + ("works" if shown == "1" else f"shows {shown!r}"))
        is_text = "stringValue" in row[4].get("userEnteredValue", {})
        parts.append('"=1+1" ' + ("is text" if is_text else "IS NOT TEXT"))
    row_count = sheet.get("properties", {}).get("gridProperties", {}).get("rowCount")
    parts.append(f"the sheet has {row_count} rows")
    return ", ".join(parts)


def _compare_append_methods(google: Google, access_token: str, file_id: str) -> None:
    cases = [
        (layout, method, _new_sheet_id(), f"{SHEET_PREFIX} {number}")
        for number, (layout, method) in enumerate(
            ((layout, method) for layout in _PREPARED_LAYOUTS for method in _APPEND_METHODS),
            start=1,
        )
    ]
    made = google.update_spreadsheet(access_token, file_id, [
        request
        for layout, _, sheet_id, title in cases
        for request in _build_prepared_sheet(layout, sheet_id, title)
    ])
    if not made.is_success:
        OUTPUT.result("Making the sheets", describe_answer(made))
        return
    refusals: dict[int, str] = {}
    for _, method, sheet_id, title in cases:
        for first_cell in ("NEW ROW 1", "NEW ROW 2"):
            answer = _append_new_row(
                google, access_token, file_id, method,
                sheet_id=sheet_id, title=title, first_cell=first_cell,
            )
            if not answer.is_success:
                refusals[sheet_id] = describe_answer(answer)
    read = google.get_spreadsheet(
        access_token, file_id,
        "sheets(properties(sheetId,gridProperties(rowCount)),data(startRow,startColumn,"
        "rowData(values(formattedValue,userEnteredValue,dataValidation(condition(type))))))",
    )
    if not read.is_success:
        OUTPUT.result("Reading the sheets", describe_answer(read))
        return
    sheets = {
        sheet["properties"].get("sheetId", 0): sheet
        for sheet in _read_object(read).get("sheets", [])
    }
    for layout in _PREPARED_LAYOUTS:
        OUTPUT.line(f"  {layout.description}:")
        for case_layout, method, sheet_id, _ in cases:
            if case_layout is layout:
                OUTPUT.result(f"  {method.description}", refusals.get(sheet_id) or (
                    _describe_new_rows(sheets.get(sheet_id, {}), layout)
                ))


# ── Whether new rows replace what is there ───────────────────────────


@dataclass(frozen=True, slots=True)
class FilledLayout:
    """A sheet by its filled cells, such as ``{"A1": "header"}``."""

    description: str
    cells: dict[str, str]
    row_count: int = 40
    # Follows the usual name of the sheet.
    title_suffix: str = ""
    is_google_table: bool = False


def _fill(first_row: int, last_row: int, columns: str = "ABCDE") -> dict[str, str]:
    return {
        f"{column}{row}": f"old {column}{row}"
        for row in range(first_row, last_row + 1) for column in columns
    }


_FILLED_LAYOUTS = (
    FilledLayout("empty sheet", {}),
    FilledLayout("column A never used", _fill(1, 4, "BCDE")),
    FilledLayout("a note in C7, below the data", {**_fill(1, 4), "C7": "old note"}),
    FilledLayout("a note in A7, below the data", {**_fill(1, 4), "A7": "old note"}),
    FilledLayout("a total in C5, right below the data", {**_fill(1, 4), "C5": "old total"}),
    FilledLayout("a note in G6, right of the data", {**_fill(1, 4), "G6": "old note"}),
    FilledLayout("an empty row inside the data", {**_fill(1, 3), **_fill(5, 6)}),
    FilledLayout("no empty row left", _fill(1, 4), row_count=4),
    FilledLayout("a name with odd characters", _fill(1, 4), title_suffix=" it's / \"é\" !A1"),
    FilledLayout("a Google table", _fill(1, 4), is_google_table=True),
)
_METHODS_FOR_FILLED_LAYOUTS = (
    *_APPEND_METHODS,
    AppendMethod("values.append on the sheet, OVERWRITE", "", "OVERWRITE"),
)
# Five rows: enough to reach the notes. One of them has nothing in column A.
_NEW_ROWS: tuple[tuple[CellValue, ...], ...] = (
    ("new 1", 12.5, True, None, "'0012"),
    ("new 2", "x", "x", "x", "x"),
    (None, "new 3", "x", "x", "x"),
    ("new 4", "x", "x", "x", "x"),
    ("new 5", "x", "x", "x", "x"),
)


def _to_cell(value: CellValue) -> dict[str, Any]:
    if value is None:
        return {}
    # Before the numbers: a bool is an int in Python.
    if isinstance(value, bool):
        return {"userEnteredValue": {"boolValue": value}}
    kind = "stringValue" if isinstance(value, str) else "numberValue"
    return {"userEnteredValue": {kind: value}}


def _build_filled_sheet(layout: FilledLayout, sheet_id: int, title: str) -> list[dict[str, Any]]:
    requests: list[dict[str, Any]] = [{"addSheet": {"properties": {
        "sheetId": sheet_id, "title": title,
        "gridProperties": {"rowCount": layout.row_count, "columnCount": 8},
    }}}]
    requests += [
        {"updateCells": {
            "start": {
                "sheetId": sheet_id, "rowIndex": int(address[1:]) - 1,
                "columnIndex": ord(address[0]) - ord("A"),
            },
            "rows": [_to_row([text])], "fields": "userEnteredValue",
        }}
        for address, text in layout.cells.items()
    ]
    if layout.is_google_table:
        requests.append({"addTable": {"table": {
            "name": f"RelayportCheck{sheet_id}",
            "range": {
                "sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 4,
                "startColumnIndex": 0, "endColumnIndex": 5,
            },
        }}})
    return requests


def _read_cells(sheet: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return what was entered in each filled cell, by address."""
    return {
        f"{chr(ord('A') + column)}{row}": cell["userEnteredValue"]
        for block in sheet.get("data", [])
        for row, row_data in enumerate(block.get("rowData", []), start=1)
        for column, cell in enumerate(row_data.get("values", []))
        if cell.get("userEnteredValue")
    }


def _describe_kept_cells(sheet: dict[str, Any], layout: FilledLayout) -> str:
    cells = _read_cells(sheet)
    address_by_text = {
        str(value["stringValue"]): address
        for address, value in cells.items() if "stringValue" in value
    }
    new = [address_by_text.get(f"new {number}", "LOST") for number in range(1, 6)]
    lost = [address for address, text in layout.cells.items() if text not in address_by_text]
    moved = [
        f"{address} to {address_by_text[text]}" for address, text in layout.cells.items()
        if text in address_by_text and address_by_text[text] != address
    ]
    parts = [f"new rows at {' '.join(new)}"]
    parts.append(f"REPLACED {' '.join(lost)}" if lost else "nothing replaced")
    if moved:
        parts.append(f"moved {', '.join(moved)}")
    if new[0] != "LOST":
        column, row = ord(new[0][0]), new[0][1:]
        kinds = [cells.get(f"{chr(column + offset)}{row}") for offset in (1, 2, 4)]
        are_right = kinds == [
            {"numberValue": 12.5}, {"boolValue": True}, {"stringValue": "'0012"},
        ]
        parts.append("values as sent" if are_right else f"VALUES CHANGED: {kinds}")
    if layout.is_google_table:
        tables = sheet.get("tables", [])
        end = tables[0]["range"].get("endRowIndex") if tables else "?"
        parts.append(f"the table ends at row {end} (was 4)")
    return ", ".join(parts)


def _check_kept_cells(google: Google, access_token: str, file_id: str) -> None:
    cases = [
        (layout, method, _new_sheet_id(), f"{SHEET_PREFIX} {number}{layout.title_suffix}")
        for number, (layout, method) in enumerate(
            (
                (layout, method)
                for layout in _FILLED_LAYOUTS for method in _METHODS_FOR_FILLED_LAYOUTS
            ),
            start=1,
        )
    ]
    made = google.update_spreadsheet(access_token, file_id, [
        request
        for layout, _, sheet_id, title in cases
        for request in _build_filled_sheet(layout, sheet_id, title)
    ])
    if not made.is_success:
        OUTPUT.result("Making the sheets", describe_answer(made))
        return
    refusals: dict[int, str] = {}
    for _, method, sheet_id, title in cases:
        if method.range_suffix is None:
            answer = google.update_spreadsheet(access_token, file_id, [{"appendCells": {
                "sheetId": sheet_id, "fields": "userEnteredValue",
                "rows": [{"values": [_to_cell(value) for value in row]} for row in _NEW_ROWS],
            }}])
        else:
            # A quote inside the quoted name of a sheet is written twice.
            quoted_title = title.replace("'", "''")
            answer = google.append_values(
                access_token, file_id, f"'{quoted_title}'{method.range_suffix}", _NEW_ROWS,
                insert_data_option=method.insert_data_option,
            )
        if not answer.is_success:
            refusals[sheet_id] = describe_answer(answer)
    read = google.get_spreadsheet(
        access_token, file_id,
        "sheets(properties(sheetId),tables(range),"
        "data(startRow,startColumn,rowData(values(userEnteredValue))))",
    )
    if not read.is_success:
        OUTPUT.result("Reading the sheets", describe_answer(read))
        return
    sheets = {
        sheet["properties"].get("sheetId", 0): sheet
        for sheet in _read_object(read).get("sheets", [])
    }
    for layout in _FILLED_LAYOUTS:
        OUTPUT.line(f"  {layout.description}:")
        for case_layout, method, sheet_id, _ in cases:
            if case_layout is layout:
                OUTPUT.result(f"  {method.description}", refusals.get(sheet_id) or (
                    _describe_kept_cells(sheets.get(sheet_id, {}), layout)
                ))
    OUTPUT.result("A sheet that does not exist", describe_answer(google.append_values(
        access_token, file_id, "'no such sheet'!A:A", _NEW_ROWS, insert_data_option="OVERWRITE",
    )))


def check_in_own_spreadsheet(
    google: Google, title: str, check: Callable[[Google, str, str], None],
) -> None:
    """One sign-in without a file, then *check* in a new spreadsheet that is deleted after it."""
    OUTPUT.title(title)
    finished = sign_in(
        google.client, "sign in with any account (it is not asked for a file)", picker=None,
    )
    if finished is None:
        return
    exchanged = google.exchange(finished.code, finished.verifier)
    OUTPUT.result("Exchange", describe_answer(exchanged))
    tokens = read_tokens(exchanged)
    if tokens is None:
        return
    created = google.create_spreadsheet(tokens.access_token)
    if not created.is_success:
        OUTPUT.result("Making a spreadsheet", describe_answer(created))
        return
    file_id = _read_object(created)["id"]
    OUTPUT.keep_secret(file_id)
    try:
        check(google, tokens.access_token, file_id)
    finally:
        deleted = google.delete_file(tokens.access_token, file_id)
        OUTPUT.result("Deleting its spreadsheet", describe_answer(deleted))


# ── The checks ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PickedFile:
    file_id: str = field(repr=False)
    # A sheet of its own that the later sign-ins append to.
    plain_sheet_id: int
    email: str = field(repr=False)


def _delete_sheets(google: Google, access_token: str, file_id: str, sheet_ids: list[int]) -> None:
    if not sheet_ids:
        return
    deleted = google.update_spreadsheet(
        access_token, file_id, [{"deleteSheet": {"sheetId": sheet_id}} for sheet_id in sheet_ids],
    )
    if not deleted.is_success:
        OUTPUT.line(f"  Could not delete the sheets named '{SHEET_PREFIX} …': delete them by hand")


def _add_sheet(
    google: Google, access_token: str, file_id: str, name: str,
) -> tuple[int, httpx.Response]:
    sheet_id = _new_sheet_id()
    return sheet_id, google.update_spreadsheet(access_token, file_id, [
        {"addSheet": {"properties": {"sheetId": sheet_id, "title": f"{SHEET_PREFIX} {name}"}}},
    ])


def _check_deleted_sheet(google: Google, access_token: str, file_id: str) -> None:
    sheet_id, added = _add_sheet(google, access_token, file_id, "deleted")
    if not added.is_success:
        OUTPUT.result("Append to a deleted sheet", f"not tested: {describe_answer(added)}")
        return
    _delete_sheets(google, access_token, file_id, [sheet_id])
    OUTPUT.result("Append to a deleted sheet", describe_answer(
        google.append_row(access_token, file_id, sheet_id, "to a deleted sheet"),
    ))


def _check_protected_sheet(google: Google, access_token: str, file_id: str) -> None:
    read = google.get_spreadsheet(access_token, file_id, SHEET_FIELDS)
    if not read.is_success:
        OUTPUT.result("List of sheets", describe_answer(read))
        return
    sheets = _read_object(read).get("sheets", [])
    OUTPUT.result("List of sheets", f"{len(sheets)} sheet(s), sheetType "
                  f"{sorted({str(s['properties'].get('sheetType')) for s in sheets})}")
    found = [
        sheet for sheet in sheets
        if sheet["properties"].get("title", "").strip().lower() == PROTECTED_SHEET_NAME
    ]
    if not found:
        OUTPUT.result("Append to a protected sheet", f"not tested: no sheet named '{PROTECTED_SHEET_NAME}'")
        return
    protected_ranges = found[0].get("protectedRanges", [])
    OUTPUT.result("What Google says of the protected sheet", str([
        {
            "requestingUserCanEdit": item.get("requestingUserCanEdit", "absent"),
            "warningOnly": item.get("warningOnly", "absent"),
            "range fields": sorted(item.get("range", {})),
        }
        for item in protected_ranges
    ]))
    if not protected_ranges or any(item.get("requestingUserCanEdit") for item in protected_ranges):
        OUTPUT.result(
            "Append to a protected sheet",
            "not tested: this account may edit it. Protect it as the file's owner, for the "
            "owner only",
        )
        return
    OUTPUT.result("Append to a protected sheet", describe_answer(google.append_row(
        access_token, file_id, found[0]["properties"].get("sheetId", 0), "to a protected sheet",
    )))


def _check_binned_file(google: Google, access_token: str) -> None:
    created = google.create_spreadsheet(access_token)
    if not created.is_success:
        OUTPUT.result("File in the bin", f"not tested: {describe_answer(created)}")
        return
    file_id = _read_object(created)["id"]
    OUTPUT.keep_secret(file_id)
    try:
        google.put_in_bin(access_token, file_id)
        OUTPUT.result("File in the bin, Drive", _describe_file(
            google.get_file(access_token, file_id)))
        OUTPUT.result("File in the bin, append", describe_answer(
            google.append_row(access_token, file_id, 0, "to a file in the bin")))
    finally:
        deleted = google.delete_file(access_token, file_id)
        if not deleted.is_success:
            OUTPUT.line("  Could not delete the spreadsheet it made: empty your Drive's bin")
    OUTPUT.result("Deleted file, Drive", _describe_file(google.get_file(access_token, file_id)))


def _check_refusals(google: Google, access_token: str, tokens: Tokens) -> None:
    OUTPUT.title("What Google answers when it refuses")
    OUTPUT.result("File never picked, Drive", _describe_file(
        google.get_file(access_token, NEVER_PICKED_FILE_ID)))
    OUTPUT.result("File never picked, list of sheets", describe_answer(
        google.get_spreadsheet(access_token, NEVER_PICKED_FILE_ID, SHEET_FIELDS)))
    OUTPUT.result("Wrong access token, Drive", _describe_file(
        google.get_file("not-a-token", NEVER_PICKED_FILE_ID)))
    OUTPUT.result("Wrong access token, Sheets", describe_answer(
        google.get_spreadsheet("not-a-token", NEVER_PICKED_FILE_ID, SHEET_FIELDS)))
    OUTPUT.result("Wrong refresh token", describe_answer(google.refresh("1//not-a-token")))
    OUTPUT.result("Wrong client secret", describe_answer(
        google.refresh(tokens.refresh_token, client_secret="not-the-secret")))
    _check_binned_file(google, access_token)


def check_picker_and_writing(google: Google) -> tuple[PickedFile, Tokens]:
    """Sign-in 1. Stops everything when PKCE or writing does not work."""
    OUTPUT.title("Sign-in 1: PKCE with the picker, and writing")
    finished = sign_in(
        google.client, "sign in with account A and pick the shared spreadsheet",
        picker={"mimetypes": SPREADSHEET_MIME_TYPE},
    )
    if finished is None or len(finished.picked_file_ids) != 1:
        raise CheckStoppedError("Sign-in 1 must return one file. Start again")
    exchanged = google.exchange(finished.code, finished.verifier)
    OUTPUT.result("PKCE with the picker", describe_answer(exchanged))
    tokens = read_tokens(exchanged)
    if tokens is None:
        raise CheckStoppedError("STOP: no tokens with PKCE and the picker. Decide again")
    access_token, file_id = tokens.access_token, finished.picked_file_ids[0]

    account = _read_object(google.get_account(access_token)).get("user", {})
    OUTPUT.keep_secret(account.get("emailAddress"), account.get("permissionId"))
    blank_names_of(account)
    OUTPUT.result("Account", f"permissionId {'yes' if account.get('permissionId') else 'NO'}, "
                  f"email {'yes' if account.get('emailAddress') else 'NO'}")
    OUTPUT.result("The picked file", _describe_file(google.get_file(access_token, file_id)))

    plain_sheet_id, added = _add_sheet(google, access_token, file_id, "plain")
    appended = google.append_row(access_token, file_id, plain_sheet_id, "first row")
    OUTPUT.result("Add a sheet", describe_answer(added))
    OUTPUT.result("Append a row to a picked file", describe_answer(appended))
    if not appended.is_success:
        raise CheckStoppedError("STOP: the token cannot write to a picked file. Decide again")

    _check_deleted_sheet(google, access_token, file_id)
    _check_protected_sheet(google, access_token, file_id)
    _delete_sheets(google, access_token, file_id, check_tables(google, access_token, file_id))
    _check_refusals(google, access_token, tokens)

    # Last, because it may end the tokens.
    OUTPUT.title("The same code a second time")
    OUTPUT.result("Second exchange", describe_answer(
        google.exchange(finished.code, finished.verifier)))
    OUTPUT.result("Refresh afterwards", describe_answer(google.refresh(tokens.refresh_token)))
    return PickedFile(file_id, plain_sheet_id, str(account.get("emailAddress", ""))), tokens


def _watch_revocation(google: Google, tokens: Tokens, file_id: str) -> None:
    """Report how long the old tokens keep working after a revoke."""
    started_at = time.monotonic()
    is_access_ended = is_refresh_ended = False
    while time.monotonic() - started_at < REVOCATION_WATCH_S:
        elapsed_s = round(time.monotonic() - started_at)
        if not is_access_ended:
            read = google.get_file(tokens.access_token, file_id)
            if not read.is_success:
                is_access_ended = True
                OUTPUT.result(f"Old access token refused after {elapsed_s} s", describe_answer(read))
        if not is_refresh_ended:
            refreshed = google.refresh(tokens.refresh_token)
            OUTPUT.keep_secret(_read_object(refreshed).get("access_token"))
            if not refreshed.is_success:
                is_refresh_ended = True
                OUTPUT.result(
                    f"Old refresh token refused after {elapsed_s} s", describe_answer(refreshed))
        if is_access_ended and is_refresh_ended:
            return
        time.sleep(2)
    OUTPUT.result(
        f"Still working after {REVOCATION_WATCH_S} s",
        f"access token {not is_access_ended}, refresh token {not is_refresh_ended}",
    )


def _report_reach(google: Google, tokens: Tokens, picked: PickedFile) -> None:
    OUTPUT.result("The earlier file, Drive", _describe_file(
        google.get_file(tokens.access_token, picked.file_id)))
    OUTPUT.result("The earlier file, append", describe_answer(google.append_row(
        tokens.access_token, picked.file_id, picked.plain_sheet_id, "after the revoke")))


def check_reconnect(google: Google, picked: PickedFile, old_tokens: Tokens) -> Tokens | None:
    """Sign-in 2, after a revoke and without the picker."""
    OUTPUT.title("Revoke")
    OUTPUT.result("Revoke", describe_answer(google.revoke(old_tokens.refresh_token)))
    _watch_revocation(google, old_tokens, picked.file_id)

    OUTPUT.title("Sign-in 2: reconnect without picking anything")
    finished = sign_in(
        google.client, "sign in with account A. No file picker should appear",
        picker=None, login_hint=picked.email,
    )
    if finished is None:
        return None
    exchanged = google.exchange(finished.code, finished.verifier)
    OUTPUT.result("Exchange", describe_answer(exchanged))
    tokens = read_tokens(exchanged)
    if tokens is not None:
        _report_reach(google, tokens, picked)
    return tokens


def check_asking_for_files_again(google: Google, picked: PickedFile) -> Tokens | None:
    """Sign-in 3: the file offered alone, the fragment, and a wrong verifier."""
    OUTPUT.title("Sign-in 3: ask for the same file, answer in the fragment, wrong verifier")
    picker = {"file_ids": picked.file_id, "allow_multiple": "true"}
    what_to_do = "sign in with account A and pick the file it offers (it should be alone)"
    finished = sign_in(
        google.client, what_to_do, picker=picker, login_hint=picked.email, uses_fragment=True,
    )
    if finished is None:
        OUTPUT.result("Fragment with the picker", "no code came back. Trying without it")
        finished = sign_in(google.client, what_to_do, picker=picker, login_hint=picked.email)
        if finished is None:
            return None
    else:
        OUTPUT.result("Fragment with the picker",
                      "works" if finished.place == "fragment" else "IGNORED, it used the query")

    wrong = google.exchange(finished.code, secrets.token_urlsafe(48))
    OUTPUT.result("Wrong verifier", describe_answer(wrong))
    if wrong.is_success:
        OUTPUT.result("PKCE", "NOT ENFORCED: a wrong verifier got tokens")
        return read_tokens(wrong)
    right = google.exchange(finished.code, finished.verifier)
    OUTPUT.result("Right verifier, same code, after the wrong one", describe_answer(right))
    tokens = read_tokens(right)
    if tokens is None:
        OUTPUT.line("  The failed exchange used up the code. One more sign-in, with the answer in the query.")
        finished = sign_in(google.client, what_to_do, picker=picker, login_hint=picked.email)
        if finished is None:
            return None
        exchanged = google.exchange(finished.code, finished.verifier)
        OUTPUT.result("Exchange", describe_answer(exchanged))
        tokens = read_tokens(exchanged)
    if tokens is not None:
        _report_reach(google, tokens, picked)
    return tokens


def check_refused_files(google: Google) -> Tokens | None:
    """Sign-in 4: files the notifier must refuse, picked on purpose."""
    OUTPUT.title("Sign-in 4: a file you can only view, and one that is not a spreadsheet")
    finished = sign_in(
        google.client,
        "sign in with account A and pick BOTH the view-only spreadsheet and the other file "
        "(hold Cmd or Ctrl)",
        picker={"allow_multiple": "true"},
    )
    if finished is None:
        return None
    exchanged = google.exchange(finished.code, finished.verifier)
    OUTPUT.result("Exchange", describe_answer(exchanged))
    tokens = read_tokens(exchanged)
    if tokens is None:
        return None
    for number, file_id in enumerate(finished.picked_file_ids, start=1):
        read = google.get_file(tokens.access_token, file_id)
        file = _read_object(read)
        OUTPUT.result(f"File {number}, Drive", _describe_file(read))
        listed = google.get_spreadsheet(tokens.access_token, file_id, SHEET_FIELDS)
        OUTPUT.result(f"File {number}, list of sheets", describe_answer(listed))
        is_spreadsheet = file.get("mimeType") == SPREADSHEET_MIME_TYPE
        if not read.is_success:
            OUTPUT.result(f"File {number}, append", "not tested: Drive refused the file")
            continue
        if is_spreadsheet and file["capabilities"].get("canEdit"):
            OUTPUT.result(f"File {number}, append", "not tested: this account may edit it")
            continue
        sheets = _read_object(listed).get("sheets", [])
        sheet_id = sheets[0]["properties"].get("sheetId", 0) if sheets else 0
        OUTPUT.result(f"File {number}, append", describe_answer(
            google.append_row(tokens.access_token, file_id, sheet_id, "to a refused file")))
    return tokens


def _run_every_check(google: Google) -> Tokens | None:
    """Run the four sign-ins. Returns the last tokens that were given."""
    picked, tokens = check_picker_and_writing(google)
    last_tokens = check_reconnect(google, picked, tokens)
    asked_again = check_asking_for_files_again(google, picked)
    last_tokens = asked_again or last_tokens
    if last_tokens is not None:
        _delete_sheets(google, last_tokens.access_token, picked.file_id, [picked.plain_sheet_id])
    else:
        OUTPUT.line(f"  No token left: delete the sheet '{SHEET_PREFIX} plain' by hand")
    return check_refused_files(google) or last_tokens


def _ask_for_client() -> GoogleClient:
    with warnings.catch_warnings():
        # Without this, getpass shows what is typed when it cannot hide it.
        warnings.simplefilter("error", getpass.GetPassWarning)
        client_id = getpass.getpass("Client id (hidden): ").strip()
        client_secret = getpass.getpass("Client secret (hidden): ").strip()
    if not client_id or not client_secret:
        raise CheckStoppedError("Both the client id and the client secret are needed")
    OUTPUT.keep_secret(client_id, client_secret, client_id.partition("-")[0])
    return GoogleClient(client_id, client_secret)


def main() -> int:
    parser = argparse.ArgumentParser(description="Ask Google what its documentation leaves open.")
    only_one = parser.add_mutually_exclusive_group()
    only_one.add_argument(
        "--only-refused-files", action="store_true", help="run sign-in 4 only",
    )
    only_one.add_argument(
        "--only-free-row", action="store_true",
        help="compare the ways to add a row, in a spreadsheet of its own. Revokes nothing",
    )
    only_one.add_argument(
        "--only-kept-cells", action="store_true",
        help="look whether new rows replace anything, in a spreadsheet of its own. "
             "Revokes nothing",
    )
    arguments = parser.parse_args()
    try:
        client = _ask_for_client()
        with serve_return_page(), httpx.Client(timeout=60) as http_client:
            google = Google(http_client, client)
            tokens = None
            if arguments.only_free_row:
                check_in_own_spreadsheet(
                    google, "Where a row lands when the empty rows hold dropdowns or a formula",
                    _compare_append_methods,
                )
            elif arguments.only_kept_cells:
                check_in_own_spreadsheet(
                    google, "Whether new rows replace what the sheet holds", _check_kept_cells,
                )
            elif arguments.only_refused_files:
                tokens = check_refused_files(google)
            else:
                tokens = _run_every_check(google)
            if tokens is not None:
                OUTPUT.title("End")
                OUTPUT.result("Revoke", describe_answer(google.revoke(tokens.refresh_token)))
    except CheckStoppedError as exc:
        OUTPUT.line(f"\n{exc}")
        OUTPUT.line(_HOW_TO_CLEAN_UP)
        return 1
    except KeyboardInterrupt:
        OUTPUT.line("\nStopped")
        OUTPUT.line(_HOW_TO_CLEAN_UP)
        return 1
    except Exception as exc:
        # Never the message: it can hold an address with a file id.
        line_numbers = [frame.lineno for frame in traceback.extract_tb(exc.__traceback__)
                        if frame.filename == __file__]
        OUTPUT.line(f"\nUnexpected {type(exc).__name__}, at lines {line_numbers} of this script")
        OUTPUT.line(_HOW_TO_CLEAN_UP)
        return 1
    OUTPUT.line("\nDone. Everything printed above can be shared.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
