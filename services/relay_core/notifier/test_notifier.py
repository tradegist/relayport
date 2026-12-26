"""Unit tests for notifier registry, loader, and dispatcher."""

from collections.abc import Generator
from typing import cast
from unittest.mock import MagicMock, patch

import httpx
import pytest
from pydantic import BaseModel

from relay_core.notifier import (
    REGISTRY,
    NotificationError,
    configured_notifier_names,
    load_notifiers,
    load_retry_config,
    notify,
)
from relay_core.notifier.webhook import WebhookNotifier
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from shared import redact_url

_KRAKEN = RelayId("kraken")

_IBKR = RelayId("ibkr")


class _SamplePayload(BaseModel):
    symbol: str


class TestRegistry:
    def test_webhook_registered(self) -> None:
        assert "webhook" in REGISTRY

    def test_registry_values_are_classes(self) -> None:
        from relay_core.notifier.base import BaseNotifier

        for cls in REGISTRY.values():
            assert issubclass(cls, BaseNotifier)


class TestLoadNotifiers:
    def test_empty_env_returns_empty(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            result = load_notifiers()
        assert result == []

    def test_blank_env_returns_empty(self) -> None:
        with patch.dict("os.environ", {"NOTIFIERS": "  "}, clear=True):
            result = load_notifiers()
        assert result == []

    def test_unknown_name_exits(self) -> None:
        with patch.dict("os.environ", {"NOTIFIERS": "bogus"}, clear=True), \
             pytest.raises(SystemExit):
            load_notifiers()

    def test_unknown_name_message_is_in_the_exit_not_the_log(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Logging the message as well printed it twice in the CLI.

        Captures from WARNING: the CLI configures no logging, so Python's
        last-resort handler prints warnings too.
        """
        with patch.dict("os.environ", {"NOTIFIERS": "bogus"}, clear=True), \
             caplog.at_level("WARNING", logger="notifier"), \
             pytest.raises(SystemExit, match="Unknown notifier 'bogus' in NOTIFIERS"):
            load_notifiers()
        assert caplog.records == []

    def test_missing_required_vars_exits(self) -> None:
        with patch.dict("os.environ", {"NOTIFIERS": "webhook"}, clear=True), \
             pytest.raises(SystemExit):
            load_notifiers()

    def test_valid_config_returns_instances(self) -> None:
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": "https://example.com/hook",
            "WEBHOOK_SECRET": "s",
        }
        with patch.dict("os.environ", env, clear=True):
            result = load_notifiers()
        assert len(result) == 1
        assert result[0].name == "webhook"

    def test_suffix_reads_suffixed_vars(self) -> None:
        env = {
            "NOTIFIERS_2": "webhook",
            "TARGET_WEBHOOK_URL_2": "https://example.com/hook2",
            "WEBHOOK_SECRET_2": "secret2",
        }
        with patch.dict("os.environ", env, clear=True):
            result = load_notifiers(suffix="_2")
        assert len(result) == 1

    def test_prefix_reads_prefixed_vars(self) -> None:
        env = {
            "IBKR_NOTIFIERS": "webhook",
            "IBKR_TARGET_WEBHOOK_URL": "https://example.com/ibkr",
            "IBKR_WEBHOOK_SECRET": "ibkr-secret",
        }
        with patch.dict("os.environ", env, clear=True):
            result = load_notifiers(prefix="IBKR_")
        assert len(result) == 1
        assert result[0].name == "webhook"

    def test_prefix_falls_back_to_generic(self) -> None:
        """IBKR_NOTIFIERS unset → falls back to NOTIFIERS."""
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": "https://example.com/hook",
            "WEBHOOK_SECRET": "s",
        }
        with patch.dict("os.environ", env, clear=True):
            result = load_notifiers(prefix="IBKR_")
        assert len(result) == 1

    def test_prefix_overrides_generic(self) -> None:
        """IBKR_NOTIFIERS is set → generic NOTIFIERS is ignored."""
        env = {
            "NOTIFIERS": "webhook",
            "TARGET_WEBHOOK_URL": "https://generic.com",
            "WEBHOOK_SECRET": "generic-s",
            "IBKR_NOTIFIERS": "webhook",
            "IBKR_TARGET_WEBHOOK_URL": "https://ibkr.com",
            "IBKR_WEBHOOK_SECRET": "ibkr-s",
        }
        with patch.dict("os.environ", env, clear=True):
            result = load_notifiers(prefix="IBKR_")
        assert len(result) == 1
        # The notifier should have used the IBKR-prefixed URL
        assert cast(WebhookNotifier, result[0])._url == "https://ibkr.com"

    def test_prefix_plus_suffix(self) -> None:
        """Prefix and suffix compose: IBKR_TARGET_WEBHOOK_URL_2."""
        env = {
            "IBKR_NOTIFIERS_2": "webhook",
            "IBKR_TARGET_WEBHOOK_URL_2": "https://ibkr-2.com",
            "IBKR_WEBHOOK_SECRET_2": "ibkr-s-2",
        }
        with patch.dict("os.environ", env, clear=True):
            result = load_notifiers(prefix="IBKR_", suffix="_2")
        assert len(result) == 1

    def test_prefix_empty_falls_back_to_generic_dry_run(self) -> None:
        """Prefix set but no IBKR_NOTIFIERS and no NOTIFIERS → dry-run."""
        with patch.dict("os.environ", {}, clear=True):
            result = load_notifiers(prefix="IBKR_")
        assert result == []


class TestConfiguredNotifierNames:
    """The unknown-name error names the var the value came from.

    Each var holds a different bogus name, so a message that quotes the
    right value but names the wrong var (or the reverse) fails.
    """

    @pytest.mark.parametrize(
        ("env", "suffix", "bad_name", "var"),
        [
            pytest.param(
                {"IBKR_NOTIFIERS": "from-prefixed", "NOTIFIERS": "from-generic"},
                "", "from-prefixed", "IBKR_NOTIFIERS",
                id="prefixed-set",
            ),
            pytest.param(
                {"NOTIFIERS": "from-generic"},
                "", "from-generic", "NOTIFIERS",
                id="prefixed-unset",
            ),
            pytest.param(
                {"IBKR_NOTIFIERS": "  ", "NOTIFIERS": "from-generic"},
                "", "from-generic", "NOTIFIERS",
                id="prefixed-blank",
            ),
            pytest.param(
                {"IBKR_NOTIFIERS_2": "from-prefixed", "NOTIFIERS_2": "from-generic"},
                "_2", "from-prefixed", "IBKR_NOTIFIERS_2",
                id="prefixed-set-suffix",
            ),
            pytest.param(
                {"NOTIFIERS_2": "from-generic"},
                "_2", "from-generic", "NOTIFIERS_2",
                id="prefixed-unset-suffix",
            ),
        ],
    )
    def test_unknown_name_names_the_var_that_supplied_it(
        self, env: dict[str, str], suffix: str, bad_name: str, var: str,
    ) -> None:
        with patch.dict("os.environ", env, clear=True), \
             pytest.raises(SystemExit) as exc_info:
            configured_notifier_names(prefix="IBKR_", suffix=suffix)
        assert str(exc_info.value) == (
            f"Unknown notifier {bad_name!r} in {var}. Available: {', '.join(REGISTRY)}"
        )


class TestNotify:
    @pytest.fixture(autouse=True)
    def _mute_send_alert(self) -> Generator[MagicMock]:
        """Stub ``send_alert`` for every test in this class.

        These tests pass ``MagicMock`` notifiers that raise on ``.send()``,
        which makes ``notify()`` reach the real ``send_alert``. With a real
        ``RESEND_API_KEY`` + ``ALERT_REPORT_EMAIL_TO`` in the environment
        (e.g. when run via ``make sync LOCAL_FILES=1``, which loads ``.env``
        before invoking ``make test``), that would POST to Resend for real.
        ``TestNotifyAlerter`` further down asserts the alerting contract
        explicitly; here we just need the no-op.
        """
        with patch("relay_core.notifier.send_alert") as m:
            yield m

    def test_dispatches_to_all(self) -> None:
        n1 = MagicMock(owner_id=None)
        n2 = MagicMock(owner_id=None)
        payload = _SamplePayload(symbol="AAPL")

        notify([n1, n2], payload)

        n1.send.assert_called_once_with(payload)
        n2.send.assert_called_once_with(payload)

    def test_empty_list_is_noop(self) -> None:
        notify([], _SamplePayload(symbol="AAPL"))  # should not raise

    def test_all_fail_raises_notification_error(self) -> None:
        n1 = MagicMock(owner_id=None)
        n1.send.side_effect = RuntimeError("boom")
        payload = _SamplePayload(symbol="AAPL")

        with pytest.raises(NotificationError) as exc_info:
            notify([n1], payload)
        assert len(exc_info.value.failures) == 1

    def test_partial_success_does_not_raise(self) -> None:
        """One backend fails, one succeeds → no exception."""
        n1 = MagicMock(owner_id=None)
        n1.send.side_effect = RuntimeError("boom")
        n2 = MagicMock(owner_id=None)
        payload = _SamplePayload(symbol="AAPL")

        notify([n1, n2], payload)  # should not raise

        n2.send.assert_called_once_with(payload)

    @patch("relay_core.notifier.time.sleep")
    def test_retries_on_retryable_error(self, mock_sleep: MagicMock) -> None:
        """5xx/network errors are retried up to retries count."""
        n1 = MagicMock(owner_id=None)
        n1.send.side_effect = [
            httpx.ConnectError("refused"),
            None,  # second attempt succeeds
        ]
        payload = _SamplePayload(symbol="AAPL")

        notify([n1], payload, retries=2, retry_delay_ms=500)

        assert n1.send.call_count == 2
        mock_sleep.assert_called_once_with(0.5)

    @patch("relay_core.notifier.time.sleep")
    def test_no_retry_on_4xx(self, mock_sleep: MagicMock) -> None:
        """4xx errors are not retried — they fail immediately."""
        resp = MagicMock()
        resp.status_code = 400
        n1 = MagicMock(owner_id=None)
        n1.send.side_effect = httpx.HTTPStatusError(
            "400", request=MagicMock(), response=resp,
        )
        payload = _SamplePayload(symbol="AAPL")

        with pytest.raises(NotificationError):
            notify([n1], payload, retries=3)

        assert n1.send.call_count == 1  # no retries
        mock_sleep.assert_not_called()

    @patch("relay_core.notifier.time.sleep")
    def test_retries_exhausted_raises(self, mock_sleep: MagicMock) -> None:
        """All retries fail → NotificationError."""
        n1 = MagicMock(owner_id=None)
        n1.send.side_effect = httpx.ConnectError("refused")
        payload = _SamplePayload(symbol="AAPL")

        with pytest.raises(NotificationError):
            notify([n1], payload, retries=2, retry_delay_ms=100)

        assert n1.send.call_count == 3  # initial + 2 retries
        assert mock_sleep.call_count == 2

    def test_no_retry_when_retries_zero(self) -> None:
        """retries=0 means no retries — single attempt only."""
        n1 = MagicMock(owner_id=None)
        n1.send.side_effect = httpx.ConnectError("refused")
        payload = _SamplePayload(symbol="AAPL")

        with pytest.raises(NotificationError):
            notify([n1], payload, retries=0)

        assert n1.send.call_count == 1


class TestNotifyAlerter:
    """Verify notify() triggers send_alert() per-backend on failure."""

    @patch("relay_core.notifier.send_alert")
    def test_failure_triggers_alert(self, mock_alert: MagicMock) -> None:
        n1 = MagicMock(owner_id=None)
        n1.instance_label = ""
        n1.display_name = ""
        n1.send.side_effect = RuntimeError("boom")

        with pytest.raises(NotificationError):
            notify([n1], _SamplePayload(symbol="AAPL"), relay_id=_IBKR)

        mock_alert.assert_called_once()
        kwargs = mock_alert.call_args.kwargs
        assert "ibkr" in kwargs["subject"]
        assert "boom" in kwargs["body"]
        assert kwargs["key"] == "MagicMock:ibkr:-"

    @patch("relay_core.notifier.send_alert")
    def test_success_does_not_alert(self, mock_alert: MagicMock) -> None:
        n1 = MagicMock(owner_id=None)
        notify([n1], _SamplePayload(symbol="AAPL"), relay_id=_IBKR)
        mock_alert.assert_not_called()

    @patch("relay_core.notifier.send_alert")
    def test_alert_per_backend_on_partial_failure(
        self, mock_alert: MagicMock,
    ) -> None:
        """Only the failing backend triggers an alert; partial-success notify
        does not raise but still alerts on the failed backend."""
        n_fail = MagicMock(owner_id=None)
        n_fail.instance_label = ""
        n_fail.display_name = ""
        n_fail.send.side_effect = RuntimeError("boom")
        n_ok = MagicMock(owner_id=None)  # succeeds

        notify([n_fail, n_ok], _SamplePayload(symbol="AAPL"), relay_id=_IBKR)

        assert mock_alert.call_count == 1

    @patch("relay_core.notifier.send_alert")
    def test_alert_exception_does_not_propagate(
        self, mock_alert: MagicMock,
    ) -> None:
        """If send_alert itself raises, it must NOT mask NotificationError."""
        mock_alert.side_effect = RuntimeError("alerter exploded")
        n1 = MagicMock(owner_id=None)
        n1.instance_label = ""
        n1.display_name = ""
        n1.send.side_effect = RuntimeError("boom")

        # The contract: send_alert is best-effort. If it raises, the caller's
        # NotificationError must still surface. We assert the *original*
        # delivery error reaches the caller.
        with pytest.raises(NotificationError):
            notify([n1], _SamplePayload(symbol="AAPL"), relay_id=_IBKR)

    @patch("relay_core.notifier.send_alert")
    def test_alert_includes_destination_and_attempts(
        self, mock_alert: MagicMock,
    ) -> None:
        n1 = MagicMock(owner_id=None)
        n1.instance_label = "_2"
        n1.display_name = ""
        n1.destination = redact_url("https://my.endpoint/hook?token=SECRET")
        n1.send.side_effect = RuntimeError("boom")

        with pytest.raises(NotificationError):
            notify([n1], _SamplePayload(symbol="AAPL"), relay_id=_KRAKEN)

        body = mock_alert.call_args.kwargs["body"]
        # Host kept, last path segment + query string redacted.
        assert "https://my.endpoint/***" in body
        assert "hook" not in body
        assert "SECRET" not in body
        assert "token=" not in body
        assert "kraken" in body
        assert "_2" in body
        assert "Attempts:    1" in body
        # Body must NOT echo the trade payload.
        assert "AAPL" not in body

    @patch("relay_core.notifier.send_alert")
    def test_alert_reports_actual_attempts_on_non_retryable_error(
        self, mock_alert: MagicMock,
    ) -> None:
        """A non-retryable 4xx exits after 1 attempt even when retries > 0."""
        import httpx
        n1 = MagicMock(owner_id=None)
        n1.instance_label = ""
        n1.display_name = ""
        resp = MagicMock(status_code=400)
        n1.send.side_effect = httpx.HTTPStatusError(
            "400", request=MagicMock(), response=resp,
        )

        with pytest.raises(NotificationError):
            notify([n1], _SamplePayload(symbol="AAPL"), relay_id=_IBKR, retries=3)

        body = mock_alert.call_args.kwargs["body"]
        assert "Attempts:    1" in body

    @patch("relay_core.notifier.send_alert")
    def test_alert_key_includes_suffix(self, mock_alert: MagicMock) -> None:
        n1 = MagicMock(owner_id=None)
        n1.instance_label = "_2"
        n1.display_name = ""
        n1.send.side_effect = RuntimeError("boom")

        with pytest.raises(NotificationError):
            notify([n1], _SamplePayload(symbol="AAPL"), relay_id=_IBKR)

        assert mock_alert.call_args.kwargs["key"] == "MagicMock:ibkr:_2"


    @patch("relay_core.notifier.send_alert")
    def test_alert_names_a_console_notifier_and_keys_on_its_id(
        self, mock_alert: MagicMock,
    ) -> None:
        """Console-built notifiers carry an id (cooldown key) and a display name."""
        n1 = MagicMock(owner_id=None)
        n1.instance_label = "3f2a9c"
        n1.display_name = "Prod hook"
        n1.destination = "https://example.com/***"
        n1.send.side_effect = RuntimeError("boom")

        with pytest.raises(NotificationError):
            notify([n1], _SamplePayload(symbol="AAPL"), relay_id=_IBKR)

        kwargs = mock_alert.call_args.kwargs
        assert kwargs["key"] == "MagicMock:ibkr:3f2a9c"
        assert "Name:        Prod hook" in kwargs["body"]
        assert "Suffix:" not in kwargs["body"]
        assert "Destination: https://example.com/***" in kwargs["body"]

    @patch("relay_core.notifier.send_alert")
    def test_alert_for_env_notifier_keeps_the_suffix_line(
        self, mock_alert: MagicMock,
    ) -> None:
        n1 = MagicMock(owner_id=None)
        n1.instance_label = ""
        n1.display_name = ""
        n1.destination = "https://example.com/***"
        n1.send.side_effect = RuntimeError("boom")

        with pytest.raises(NotificationError):
            notify([n1], _SamplePayload(symbol="AAPL"), relay_id=_IBKR)

        body = mock_alert.call_args.kwargs["body"]
        assert "Suffix:      (none)" in body
        assert "Name:" not in body

    @patch("relay_core.notifier.time.sleep")
    @patch("relay_core.notifier.send_alert")
    def test_url_of_a_console_notifier_is_in_no_log_and_no_alert(
        self, mock_alert: MagicMock, _mock_sleep: MagicMock, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The console stores the URL encrypted; httpx puts it in the exception text."""
        from relay_core.notifier.webhook import WebhookConfig

        url = "https://example.com/hook/TOKEN"
        response = httpx.Response(503, request=httpx.Request("POST", url))
        with patch.dict("os.environ", {}, clear=True):
            stored = WebhookNotifier(
                WebhookConfig(url=url, secret="s"), instance_label="n1",
                owner_id=OwnerId("a" * 32),
            )
            from_env = WebhookNotifier(WebhookConfig(url=url, secret="s"))
        for notifier, is_url_shown in ((stored, False), (from_env, True)):
            caplog.clear()
            mock_alert.reset_mock()
            with patch("relay_core.notifier.webhook.httpx.post", return_value=response), \
                 caplog.at_level("DEBUG"), pytest.raises(NotificationError):
                notify(
                    [notifier], _SamplePayload(symbol="AAPL"), relay_id=_IBKR,
                    owner_id=notifier.owner_id, retries=1,
                )
            body = mock_alert.call_args.kwargs["body"]
            assert ("TOKEN" in caplog.text) is is_url_shown
            assert ("TOKEN" in body) is is_url_shown
            assert "503" in caplog.text
            assert "503" in body

    @patch("relay_core.notifier.time.sleep")
    @patch("relay_core.notifier.send_alert")
    def test_every_log_line_and_the_alert_name_a_console_notifier_by_id(
        self, mock_alert: MagicMock, _mock_sleep: MagicMock, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Without the URL, the id is what leads from a log line to the notifier."""
        from relay_core.notifier.webhook import WebhookConfig

        url = "https://example.com/hook/TOKEN"
        request = httpx.Request("POST", url)
        with patch.dict("os.environ", {}, clear=True):
            failing, working = (
                WebhookNotifier(
                    WebhookConfig(url=url, secret="s"), instance_label=notifier_id,
                    display_name="Orders", owner_id=OwnerId("a" * 32),
                )
                for notifier_id in ("id-failing", "id-working")
            )
        with patch("relay_core.notifier.webhook.httpx.post", side_effect=[
            httpx.Response(503, request=request), httpx.Response(503, request=request),
            httpx.Response(200, request=request),
        ]), caplog.at_level("INFO"):
            notify(
                [failing, working], _SamplePayload(symbol="AAPL"), relay_id=_IBKR,
                owner_id=failing.owner_id, retries=1,
            )
        assert [record.getMessage() for record in caplog.records] == [
            "Notifier WebhookNotifier id-failing attempt 1/2 failed: HTTP 503 — retrying in 1.0s",
            "Notifier WebhookNotifier id-failing failed after 2 attempt(s): HTTP 503",
            "WebhookNotifier id-working: webhook sent — status 200",
            "1/2 notifier(s) failed: WebhookNotifier id-failing — fills will be marked "
            "processed (partial success)",
        ]
        assert "Id:          id-failing\n" in mock_alert.call_args.kwargs["body"]

    @patch("relay_core.notifier.send_alert")
    def test_log_lines_of_an_env_notifier_are_unchanged(
        self, _mock_alert: MagicMock, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from relay_core.notifier.webhook import WebhookConfig

        request = httpx.Request("POST", "https://example.com/hook")
        with patch.dict("os.environ", {}, clear=True):
            notifier = WebhookNotifier(
                WebhookConfig(url="https://example.com/hook", secret="s"), instance_label="_2",
            )
        with patch("relay_core.notifier.webhook.httpx.post", side_effect=[
            httpx.Response(200, request=request), httpx.ReadTimeout("timed out"),
        ]), caplog.at_level("INFO"):
            notify([notifier], _SamplePayload(symbol="AAPL"), relay_id=_IBKR)
            with pytest.raises(NotificationError, match=r"^All notifiers failed: WebhookNotifier$"):
                notify([notifier], _SamplePayload(symbol="AAPL"), relay_id=_IBKR)
        assert [record.getMessage() for record in caplog.records] == [
            "Webhook sent — status 200",
            "Notifier WebhookNotifier failed after 1 attempt(s): timed out",
        ]

    @patch("relay_core.notifier.send_alert")
    def test_alert_uses_the_real_notifier_destination(
        self, mock_alert: MagicMock,
    ) -> None:
        """End to end with a real WebhookNotifier: the alert body is redacted."""
        from relay_core.notifier.webhook import WebhookConfig

        with patch.dict("os.environ", {}, clear=True):
            notifier = WebhookNotifier(
                WebhookConfig(url="https://example.com/hook/TOKEN?k=SECRET", secret="s"),
            )
        with patch("relay_core.notifier.webhook.httpx.post", side_effect=RuntimeError("boom")), \
             pytest.raises(NotificationError):
            notify([notifier], _SamplePayload(symbol="AAPL"), relay_id=_IBKR)

        body = mock_alert.call_args.kwargs["body"]
        assert "Destination: https://example.com/hook/***" in body
        assert "TOKEN" not in body
        assert "SECRET" not in body


class TestLoadRetryConfig:
    def test_defaults(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            retries, delay = load_retry_config()
        assert retries == 0
        assert delay == 1000

    def test_reads_env_vars(self) -> None:
        env = {"NOTIFY_RETRIES": "3", "NOTIFY_RETRY_DELAY_MS": "2000"}
        with patch.dict("os.environ", env, clear=True):
            retries, delay = load_retry_config()
        assert retries == 3
        assert delay == 2000

    def test_prefix_overrides_generic(self) -> None:
        env = {
            "NOTIFY_RETRIES": "1",
            "IBKR_NOTIFY_RETRIES": "3",
            "NOTIFY_RETRY_DELAY_MS": "500",
            "IBKR_NOTIFY_RETRY_DELAY_MS": "2000",
        }
        with patch.dict("os.environ", env, clear=True):
            retries, delay = load_retry_config(prefix="IBKR_")
        assert retries == 3
        assert delay == 2000

    def test_prefix_falls_back_to_generic(self) -> None:
        env = {"NOTIFY_RETRIES": "2", "NOTIFY_RETRY_DELAY_MS": "1500"}
        with patch.dict("os.environ", env, clear=True):
            retries, delay = load_retry_config(prefix="IBKR_")
        assert retries == 2
        assert delay == 1500

    def test_retries_out_of_range_raises(self) -> None:
        env = {"NOTIFY_RETRIES": "10"}
        with patch.dict("os.environ", env, clear=True), \
             pytest.raises(SystemExit, match="0-5"):
            load_retry_config()

    def test_negative_retries_raises(self) -> None:
        env = {"NOTIFY_RETRIES": "-1"}
        with patch.dict("os.environ", env, clear=True), \
             pytest.raises(SystemExit, match="0-5"):
            load_retry_config()

    def test_delay_out_of_range_raises(self) -> None:
        env = {"NOTIFY_RETRY_DELAY_MS": "50000"}
        with patch.dict("os.environ", env, clear=True), \
             pytest.raises(SystemExit, match="0-30000"):
            load_retry_config()

    def test_invalid_value_raises(self) -> None:
        env = {"NOTIFY_RETRIES": "abc"}
        with patch.dict("os.environ", env, clear=True), \
             pytest.raises(SystemExit, match="must be an integer"):
            load_retry_config()
