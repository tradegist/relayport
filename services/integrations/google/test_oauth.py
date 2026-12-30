"""Unit tests for signing in with Google: the address, tokens, revocation."""

import unittest
from urllib.parse import parse_qs, urlsplit

import httpx

from integrations.google.errors import (
    GoogleClientRefusedError,
    GoogleUnavailableError,
    GrantRefusedError,
    ScopeNotGrantedError,
)
from integrations.google.oauth import (
    FILE_SCOPE,
    SPREADSHEET_MIME_TYPE,
    build_code_challenge,
    build_sign_in_address,
    exchange_code,
    refresh_access_token,
    revoke_grant,
)
from integrations.google.settings import GoogleClient
from integrations.google.test_support import CLIENT, RETURN_ADDRESS, FakeGoogleTestCase


class TestBuildSignInAddress(unittest.TestCase):
    def _parameters(self, *, has_file_picker: bool, email: str | None) -> dict[str, list[str]]:
        address = build_sign_in_address(
            CLIENT, return_address=RETURN_ADDRESS, state="s", code_challenge="c",
            has_file_picker=has_file_picker, email=email,
        )
        self.assertNotIn(CLIENT.client_secret, address)
        return parse_qs(urlsplit(address).query)

    def test_with_the_file_picker(self) -> None:
        self.assertEqual(self._parameters(has_file_picker=True, email="a+b@example.com"), {
            "client_id": [CLIENT.client_id], "redirect_uri": [RETURN_ADDRESS],
            "response_type": ["code"], "scope": [FILE_SCOPE], "state": ["s"],
            "code_challenge": ["c"], "code_challenge_method": ["S256"],
            "access_type": ["offline"], "prompt": ["consent"],
            "trigger_onepick": ["true"], "mimetypes": [SPREADSHEET_MIME_TYPE],
            "login_hint": ["a+b@example.com"],
        })

    def test_without_picker_and_account(self) -> None:
        parameters = self._parameters(has_file_picker=False, email=None)
        self.assertFalse({"trigger_onepick", "mimetypes", "login_hint"} & set(parameters))

    def test_files_that_are_offered(self) -> None:
        address = build_sign_in_address(
            CLIENT, return_address=RETURN_ADDRESS, state="s", code_challenge="c",
            has_file_picker=True, offered_file_ids=["file-1", "file-2"], email=None,
        )
        parameters = parse_qs(urlsplit(address).query)
        self.assertEqual(
            {name: parameters.get(name) for name in (
                "trigger_onepick", "file_ids", "allow_multiple", "mimetypes",
            )},
            {
                "trigger_onepick": ["true"], "file_ids": ["file-1,file-2"],
                "allow_multiple": ["true"], "mimetypes": None,
            },
        )

    def test_code_challenge_is_the_one_of_the_standard(self) -> None:
        # RFC 7636, appendix B.
        self.assertEqual(
            build_code_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        )


class TestTokens(FakeGoogleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.account = self.google.add_account("person@example.com")

    def _exchange(self, code: str, verifier: str = "v", client: GoogleClient = CLIENT) -> str:
        tokens = exchange_code(
            client, code=code, verifier=verifier, return_address=RETURN_ADDRESS,
        )
        for secret in (tokens.refresh_token, tokens.access_token.value):
            self.assertNotIn(secret, repr(tokens))
        return tokens.refresh_token

    def test_code_gives_a_refresh_token_that_works(self) -> None:
        refresh_token = self._exchange(self.google.issue_code_for_verifier(self.account, "v"))
        token = refresh_access_token(CLIENT, refresh_token)
        self.assertIn(token.value, self.google.access_tokens)

    def test_wrong_verifier_and_used_code_are_refused(self) -> None:
        with self.assertRaises(GrantRefusedError):
            self._exchange(self.google.issue_code_for_verifier(self.account, "v"), "other")
        code = self.google.issue_code_for_verifier(self.account, "v")
        self._exchange(code)
        with self.assertRaises(GrantRefusedError):
            self._exchange(code)

    def test_unticked_scope_is_refused(self) -> None:
        for scope in ("", "openid", f"{FILE_SCOPE}.metadata.readonly"):
            code = self.google.issue_code_for_verifier(self.account, "v", scope=scope)
            with self.subTest(scope=scope), self.assertRaises(ScopeNotGrantedError):
                self._exchange(code)

    def test_wrong_client_is_the_hosts_problem(self) -> None:
        wrong = GoogleClient(CLIENT.client_id, "wrong")
        code = self.google.issue_code_for_verifier(self.account, "v")
        with self.assertRaises(GoogleClientRefusedError):
            self._exchange(code, client=wrong)
        with self.assertRaises(GoogleClientRefusedError):
            refresh_access_token(wrong, "any")

    def test_what_each_answer_of_the_token_endpoint_means(self) -> None:
        cases: list[tuple[httpx.Response | Exception, type[Exception]]] = [
            (httpx.Response(400, json={"error": "invalid_grant"}), GrantRefusedError),
            (httpx.Response(401, json={"error": "invalid_client"}), GoogleClientRefusedError),
            (httpx.Response(401, json={"error": "deleted_client"}), GoogleClientRefusedError),
            (httpx.Response(400, json={"error": "redirect_uri_mismatch"}), GoogleClientRefusedError),
            (httpx.Response(400, json={"error": "invalid_request"}), GoogleUnavailableError),
            (httpx.Response(429, json={"error": "rate_limit"}), GoogleUnavailableError),
            (httpx.Response(500, json={"error": "invalid_grant"}), GoogleUnavailableError),
            (httpx.Response(503, content=b"<html>"), GoogleUnavailableError),
            (httpx.Response(200, json={"access_token": "secret"}), GoogleUnavailableError),
            (httpx.ReadTimeout("slow"), GoogleUnavailableError),
        ]
        for answer, expected in cases:
            self.google.answer("refresh", answer)
            with self.subTest(answer=repr(answer)), self.assertRaises(expected) as ctx:
                refresh_access_token(CLIENT, "secret-token")
            self.assertNotIn("secret", str(ctx.exception))

    def test_revocation_ends_the_token(self) -> None:
        refresh_token = self._exchange(self.google.issue_code_for_verifier(self.account, "v"))
        revoke_grant(refresh_token)
        with self.assertRaises(GrantRefusedError):
            refresh_access_token(CLIENT, refresh_token)
        # Already gone: nothing is left to do.
        revoke_grant(refresh_token)

    def test_revocation_that_did_not_happen_is_reported(self) -> None:
        for answer in (httpx.Response(503), httpx.ConnectError("down")):
            self.google.answer("revoke", answer)
            with self.subTest(answer=repr(answer)), self.assertRaises(GoogleUnavailableError):
                revoke_grant("token")
