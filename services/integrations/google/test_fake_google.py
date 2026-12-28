"""The fake Google answers like the real one did.

``RECORDED`` is what ``scripts/google_sign_in_check.py`` printed against the
real Google on 2026-12-28: the status and the names of the fields, and the
codes that say what went wrong.
"""

from typing import NamedTuple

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
        self.assertEqual(self._post(REVOCATION_URL, token=refresh_token).status_code, 200)
        answers["revoked refresh token"] = self._post(
            TOKEN_URL, grant_type="refresh_token", client_id=CLIENT.client_id,
            client_secret=CLIENT.client_secret, refresh_token=refresh_token,
        )
        self.assertEqual({name: _describe(answer) for name, answer in answers.items()}, RECORDED)
