"""Tests for the redaction / safe-logging helpers."""

from shared.redact import redact_url, safe_http_error_context


class TestRedactUrl:
    def test_masks_last_path_segment(self) -> None:
        assert (
            redact_url("https://discord.com/api/webhooks/123/SECRET_TOKEN")
            == "https://discord.com/api/webhooks/123/***"
        )

    def test_masks_slack_style_token(self) -> None:
        assert (
            redact_url("https://hooks.slack.com/services/T0/B0/SECRET")
            == "https://hooks.slack.com/services/T0/B0/***"
        )

    def test_drops_query_string(self) -> None:
        assert (
            redact_url("https://api.example.com/webhook?token=SECRET")
            == "https://api.example.com/***"
        )

    def test_drops_fragment(self) -> None:
        assert (
            redact_url("https://api.example.com/webhook/abc#frag")
            == "https://api.example.com/webhook/***"
        )

    def test_drops_query_and_fragment(self) -> None:
        assert (
            redact_url("https://api.example.com/webhook/abc?k=v#frag")
            == "https://api.example.com/webhook/***"
        )

    def test_handles_trailing_slash(self) -> None:
        # Trailing slash leaves the last segment empty — mask the one before.
        assert (
            redact_url("https://api.example.com/webhook/abc/")
            == "https://api.example.com/webhook/***/"
        )

    def test_root_path(self) -> None:
        # No path segment to mask — return host as-is.
        assert redact_url("https://example.com") == "https://example.com"

    def test_root_path_with_slash(self) -> None:
        assert redact_url("https://example.com/") == "https://example.com/"

    def test_passes_through_empty_string(self) -> None:
        assert redact_url("") == ""

    def test_text_that_is_not_a_url_with_a_host_is_not_shown(self) -> None:
        # Most likely an address written wrongly, with its secrets in it.
        for text in (
            "user:password@api.example.com/hook/SECRET",
            "api.example.com/hook/SECRET?token=SECRET",
            "//user:password@api.example.com/hook/SECRET",
            "http:/user:password@api.example.com/hook/SECRET",
            "http://user:password@/hook/SECRET",
            "http://:pass/word@api.example.com/hook/SECRET",
            '"https://user:password@api.example.com/hook/SECRET"',
            "SECRET",
        ):
            assert redact_url(text) == "<redacted>", text

    def test_preserves_port(self) -> None:
        assert (
            redact_url("https://api.example.com:8443/webhook/SECRET")
            == "https://api.example.com:8443/webhook/***"
        )

    def test_http_scheme(self) -> None:
        assert (
            redact_url("http://internal.local/hook/abc")
            == "http://internal.local/hook/***"
        )

    def test_strips_basic_auth_credentials(self) -> None:
        assert (
            redact_url("https://user:password@api.example.com/hook/abc")
            == "https://api.example.com/hook/***"
        )

    def test_strips_username_only_userinfo(self) -> None:
        assert (
            redact_url("https://user@api.example.com/hook/abc")
            == "https://api.example.com/hook/***"
        )

    def test_strips_userinfo_and_preserves_port(self) -> None:
        assert (
            redact_url("https://user:pass@api.example.com:8443/hook/abc")
            == "https://api.example.com:8443/hook/***"
        )

    def test_ipv6_host_is_bracketed(self) -> None:
        assert (
            redact_url("https://[::1]:8080/hook/abc")
            == "https://[::1]:8080/hook/***"
        )

    def test_ipv6_host_with_userinfo(self) -> None:
        assert (
            redact_url("https://user:pass@[::1]:8080/hook/abc")
            == "https://[::1]:8080/hook/***"
        )


class TestSafeHttpErrorContext:
    @staticmethod
    def _context(
        *, content: bytes = b"", headers: dict[str, str] | None = None,
        is_body_cut: bool = False,
    ) -> str:
        return safe_http_error_context(headers or {}, content, is_body_cut=is_body_cut)

    def test_includes_json_body(self) -> None:
        ctx = self._context(
            content=b'{"error":"invalid_signature"}',
            headers={"Content-Type": "application/json"},
        )
        assert "invalid_signature" in ctx
        assert ctx.startswith("body: ")

    def test_includes_text_plain_body(self) -> None:
        ctx = self._context(
            content=b"quota exceeded",
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )
        assert "quota exceeded" in ctx

    def test_omits_html_body(self) -> None:
        """HTML error pages (often huge, often unrelated) are summarised only."""
        ctx = self._context(
            content=b"<html><body>500 Internal Server Error</body></html>",
            headers={"Content-Type": "text/html"},
        )
        assert "Internal Server Error" not in ctx
        assert "text/html" in ctx
        assert "omitted" in ctx

    def test_omits_binary_body(self) -> None:
        ctx = self._context(
            content=b"\x00\x01\x02PNG",
            headers={"Content-Type": "application/octet-stream"},
        )
        assert "PNG" not in ctx
        assert "application/octet-stream" in ctx
        assert "omitted" in ctx

    def test_omits_body_when_content_type_missing(self) -> None:
        ctx = self._context(content=b"some response")
        assert "some response" not in ctx
        assert "unknown" in ctx

    def test_empty_body_no_context(self) -> None:
        assert self._context() == ""

    def test_caps_long_text_body(self) -> None:
        big_body = "x" * 5000
        ctx = self._context(
            content=big_body.encode(),
            headers={"Content-Type": "text/plain"},
        )
        # Body is capped — must not contain the full 5000 chars.
        assert len(ctx) < 1000
        assert ctx.count("x") == 500

    def test_surfaces_request_id_header(self) -> None:
        ctx = self._context(
            content=b'{"err":"oops"}',
            headers={
                "Content-Type": "application/json",
                "X-Request-Id": "req_abc123",
            },
        )
        assert "x-request-id=req_abc123" in ctx
        assert "oops" in ctx

    def test_surfaces_correlation_id_header(self) -> None:
        ctx = self._context(
            content=b"err",
            headers={
                "Content-Type": "text/plain",
                "X-Correlation-Id": "corr_999",
            },
        )
        assert "x-correlation-id=corr_999" in ctx

    def test_header_names_in_any_case(self) -> None:
        ctx = self._context(
            content=b"err", headers={"content-type": "Text/Plain", "x-request-id": "req_1"},
        )
        assert ctx == "x-request-id=req_1 — body: err"

    def test_caps_request_id(self) -> None:
        ctx = self._context(headers={"X-Request-Id": "r" * 5000})
        assert ctx == "x-request-id=" + "r" * 100

    def test_omits_compressed_body(self) -> None:
        """A body with an encoding is not decompressed, so it is not text to show."""
        ctx = self._context(
            content=b"\x1f\x8b\x08compressed",
            headers={"Content-Type": "text/plain", "Content-Encoding": "gzip"},
        )
        assert ctx == "body: <13 bytes of text/plain, omitted>"

    def test_body_that_was_cut_says_that_there_was_more(self) -> None:
        ctx = self._context(
            content=b"\x00" * 64, headers={"Content-Type": "image/png"}, is_body_cut=True,
        )
        assert ctx == "body: <more than 64 bytes of image/png, omitted>"

    def test_text_that_is_not_utf8_does_not_raise(self) -> None:
        ctx = self._context(content=b"caf\xe9", headers={"Content-Type": "text/plain"})
        assert ctx == "body: caf\ufffd"
