"""The fake Google answers like the real one did.

``RECORDED`` is what ``scripts/google_sign_in_check.py`` printed against the
real Google on 2026-12-28 and 2026-12-30: the status and the names of the
fields, and the codes that say what went wrong. Of the writes, the status and
the code were recorded; the fields of an accepted one are those of Google's
reference.
"""

from typing import NamedTuple
from urllib.parse import quote

import httpx

from integrations.google.drive import DRIVE_URL
from integrations.google.oauth import REVOCATION_URL, TOKEN_URL
from integrations.google.sheets import SHEETS_URL
from integrations.google.test_support import CLIENT, RETURN_ADDRESS, FakeGoogleTestCase

_FILE = "file-id-0123456789"


class _Recorded(NamedTuple):
    status: int
    fields: set[str]
    code: str = ""


_OAUTH_ERROR = {"error", "error_description"}

RECORDED = {
    "code": _Recorded(200, {
        "access_token", "expires_in", "refresh_token", "refresh_token_expires_in", "scope",
        "token_type",
    }),
    "code with a wrong verifier": _Recorded(400, _OAUTH_ERROR, "invalid_grant"),
    "code used twice": _Recorded(400, _OAUTH_ERROR, "invalid_grant"),
    "wrong client secret": _Recorded(401, _OAUTH_ERROR, "invalid_client"),
    "revoked refresh token": _Recorded(400, _OAUTH_ERROR, "invalid_grant"),
    "Drive, file never picked": _Recorded(404, {"code", "errors", "message"}, "notFound"),
    "Sheets, file never picked": _Recorded(404, {"code", "message", "status"}, "NOT_FOUND"),
    "Drive, wrong access token": _Recorded(401, {"code", "errors", "message"}, "authError"),
    "Sheets, wrong access token": _Recorded(401, {"code", "message", "status"}, "UNAUTHENTICATED"),
    "write, file never picked": _Recorded(404, {"code", "message", "status"}, "NOT_FOUND"),
    "write, file to view only": _Recorded(403, {"code", "message", "status"}, "PERMISSION_DENIED"),
    "write, deleted sheet": _Recorded(400, {"code", "message", "status"}, "INVALID_ARGUMENT"),
    "write, protected sheet": _Recorded(400, {"code", "message", "status"}, "INVALID_ARGUMENT"),
    "write, file in the bin": _Recorded(200, {"spreadsheetId", "replies"}),
    "write": _Recorded(200, {"spreadsheetId", "replies"}),
    "write by name": _Recorded(200, {"spreadsheetId", "updates"}),
    "write by name, no such sheet": _Recorded(
        400, {"code", "message", "status"}, "INVALID_ARGUMENT",
    ),
}


def _describe(response: httpx.Response) -> _Recorded:
    body = response.json()
    error = body.get("error")
    if isinstance(error, dict):
        code = error.get("status") or error["errors"][0]["reason"]
        return _Recorded(response.status_code, set(error), code)
    return _Recorded(response.status_code, set(body), error or "")


class TestFakeGoogleAnswersLikeTheRealOne(FakeGoogleTestCase):
    def _post(self, url: str, **form: str) -> httpx.Response:
        return self.google.handle(httpx.Request("POST", url, data=form))

    def _get(self, url: str, token: str) -> httpx.Response:
        return self.google.handle(
            httpx.Request("GET", url, headers={"Authorization": f"Bearer {token}"}),
        )

    def _write(self, token: str, file_id: str, sheet_id: int = 0) -> httpx.Response:
        return self.google.handle(httpx.Request(
            "POST", f"{SHEETS_URL}/{file_id}:batchUpdate",
            headers={"Authorization": f"Bearer {token}"},
            json={"requests": [{"appendCells": {
                "sheetId": sheet_id, "fields": "userEnteredValue",
                "rows": [{"values": [{"userEnteredValue": {"stringValue": "x"}}]}],
            }}]},
        ))

    def _write_by_name(self, token: str, title: str, body: object) -> httpx.Response:
        a1_range = quote(f"'{title}'!A:A", safe="")
        return self.google.handle(httpx.Request(
            "POST", f"{SHEETS_URL}/plain-file-0123/values/{a1_range}:append",
            headers={"Authorization": f"Bearer {token}"},
            params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}, json=body,
        ))

    def _exchange(self, code: str, verifier: str, secret: str = CLIENT.client_secret) -> httpx.Response:
        return self._post(
            TOKEN_URL, grant_type="authorization_code", client_id=CLIENT.client_id,
            client_secret=secret, code=code, code_verifier=verifier, redirect_uri=RETURN_ADDRESS,
        )

    def test_every_recorded_answer(self) -> None:
        account = self.google.add_account("person@example.com")
        account.add_file(_FILE)
        code = self.google.issue_code_for_verifier(account, "v")
        answers = {
            "code with a wrong verifier": self._exchange(
                self.google.issue_code_for_verifier(account, "v"), "other",
            ),
            "wrong client secret": self._exchange(code, "v", secret="wrong"),
            "code": (tokens := self._exchange(code, "v")),
            "code used twice": self._exchange(code, "v"),
            "Drive, wrong access token": self._get(f"{DRIVE_URL}/files/{_FILE}", "wrong"),
            "Sheets, wrong access token": self._get(f"{SHEETS_URL}/{_FILE}", "wrong"),
        }
        access_token, refresh_token = (
            tokens.json()[name] for name in ("access_token", "refresh_token")
        )
        answers |= {
            "Drive, file never picked": self._get(f"{DRIVE_URL}/files/{_FILE}", access_token),
            "Sheets, file never picked": self._get(f"{SHEETS_URL}/{_FILE}", access_token),
        }
        for file_id, properties in (
            ("plain-file-0123", {}), ("binned-file-0123", {"trashed": True}),
            ("viewed-file-0123", {"can_edit": False}),
            ("protected-file-0123", {"sheets": [{
                "properties": {"sheetId": 0, "title": "T", "sheetType": "GRID"},
                "protectedRanges": [{"range": {}}],
            }]}),
        ):
            account.add_file(file_id, **properties)
            account.picked.add(file_id)
        answers |= {
            "write": self._write(access_token, "plain-file-0123"),
            "write, file in the bin": self._write(access_token, "binned-file-0123"),
            "write, file to view only": self._write(access_token, "viewed-file-0123"),
            "write, protected sheet": self._write(access_token, "protected-file-0123"),
            "write, deleted sheet": self._write(access_token, "plain-file-0123", sheet_id=9),
            "write, file never picked": self._write(access_token, _FILE),
            "write by name": self._write_by_name(access_token, "Sheet1", {"values": [["x"]]}),
            "write by name, no such sheet": self._write_by_name(
                access_token, "Gone", {"values": [["x"]]},
            ),
        }
        self.assertEqual(self._post(REVOCATION_URL, token=refresh_token).status_code, 200)
        answers["revoked refresh token"] = self._post(
            TOKEN_URL, grant_type="refresh_token", client_id=CLIENT.client_id,
            client_secret=CLIENT.client_secret, refresh_token=refresh_token,
        )
        self.assertEqual({name: _describe(answer) for name, answer in answers.items()}, RECORDED)

    def test_writes_that_google_does_not_take(self) -> None:
        """What Google's reference says of the request, so that ours is checked."""
        account = self.google.add_account("person@example.com")
        file = account.add_file(_FILE)
        account.picked.add(_FILE)
        self.google.access_tokens["token"] = account
        rows = [{"values": [{"userEnteredValue": {"numberValue": 1}}]}]

        def cells(*values: object) -> dict[str, object]:
            return {"sheetId": 0, "fields": "userEnteredValue", "rows": [{"values": list(values)}]}

        refused: dict[str, dict[str, object]] = {
            "no fields": {"sheetId": 0, "rows": rows},
            "empty fields": {"sheetId": 0, "rows": rows, "fields": ""},
            "unknown field": {"sheetId": 0, "rows": rows, "fields": "userEnteredValue", "sheet": 1},
            "sheet id as text": {"sheetId": "0", "rows": rows, "fields": "userEnteredValue"},
            "bare cell": cells("text"),
            "two values": cells({"userEnteredValue": {"stringValue": "a", "numberValue": 1}}),
            "unknown value": cells({"userEnteredValue": {"dateValue": "2026-01-01"}}),
            "number as text": cells({"userEnteredValue": {"stringValue": 1}}),
            "boolean as number": cells({"userEnteredValue": {"numberValue": True}}),
            # The good cell before it is not written either.
            "good and bad": cells({"userEnteredValue": {"numberValue": 1}}, "text"),
        }
        for name, append in refused.items():
            with self.subTest(name):
                answer = self.google.handle(httpx.Request(
                    "POST", f"{SHEETS_URL}/{_FILE}:batchUpdate",
                    headers={"Authorization": "Bearer token"},
                    json={"requests": [{"appendCells": append}]},
                ))
                self.assertEqual(answer.status_code, 400)
        self.assertEqual(file.rows, {})

    def test_writes_by_name_that_google_does_not_take(self) -> None:
        account = self.google.add_account("person@example.com")
        file = account.add_file("plain-file-0123")
        account.picked.add(file.id)
        self.google.access_tokens["token"] = account
        refused: dict[str, object] = {
            "no values": {}, "unknown field": {"values": [["x"]], "sheet": 1},
            "a row that is no list": {"values": ["x"]},
            "a cell that is no value": {"values": [["x", {"stringValue": "x"}]]},
        }
        for name, body in refused.items():
            with self.subTest(name):
                self.assertEqual(self._write_by_name("token", "Sheet1", body).status_code, 400)
        self.assertEqual(file.rows, {})

    def test_rows_by_name_begin_at_the_top_when_the_first_column_was_never_used(self) -> None:
        """Recorded on 2026-12-30: the header moved down."""
        account = self.google.add_account("person@example.com")
        file = account.add_file("plain-file-0123")
        account.picked.add(file.id)
        self.google.access_tokens["token"] = account
        new: dict[str, object] = {"stringValue": "new"}
        header: dict[str, object] = {"stringValue": "header"}
        cases: list[tuple[list[list[dict[str, object]]], list[list[dict[str, object]]]]] = [
            ([[{}, header]], [[new], [{}, header]]), ([[header]], [[header], [new]]),
        ]
        for there, expected in cases:
            with self.subTest(there=there):
                file.rows[0] = list(there)
                self._write_by_name("token", "Sheet1", {"values": [["new"]]})
                self.assertEqual(file.rows[0], expected)
