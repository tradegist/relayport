"""Webhook notifier — HMAC-SHA256 signed POST to a target URL."""

import hashlib
import hmac
import logging
from dataclasses import dataclass
from typing import Self

import httpx
from pydantic import BaseModel

from relay_core.env import get_env
from relay_core.owner_id import OwnerId
from relay_core.tls_context import get_tls_context
from shared import redact_url, safe_http_error_context

from ..base import EnvBuildableNotifier, NotifierSendError, describe_notifier
from ..debug_inbox import debug_webhook_url

log = logging.getLogger("notifier.webhook")

# Generous read budget: receivers that only ack after processing (or that
# sit on a cold-started serverless runtime) can take well over 10s to
# respond even though they accepted the request. A premature read timeout
# is counted as a delivery failure and triggers a duplicate re-send.
_TIMEOUT = httpx.Timeout(10.0, read=30.0)


# ---------------------------------------------------------------------------
# Env var getters — single source of truth, .strip() applied once
# ---------------------------------------------------------------------------

def _get_target_webhook_url(prefix: str, suffix: str) -> str:
    return get_env("TARGET_WEBHOOK_URL", prefix, suffix)


def _get_webhook_secret(prefix: str, suffix: str) -> str:
    return get_env("WEBHOOK_SECRET", prefix, suffix)


def _get_webhook_header_name(prefix: str, suffix: str) -> str:
    return get_env("WEBHOOK_HEADER_NAME", prefix, suffix)


def _get_webhook_header_value(prefix: str, suffix: str) -> str:
    return get_env("WEBHOOK_HEADER_VALUE", prefix, suffix)


def _rejected(exc: httpx.HTTPStatusError) -> NotifierSendError:
    """The receiver answered with an error status. Only a 5xx is worth another try."""
    response = exc.response
    # Surface a sanitised diagnostic context (request-id, capped
    # text/json body) so downstream logs and alert emails can
    # show *why* the receiver rejected the request without
    # echoing arbitrary HTML/binary content.
    context = safe_http_error_context(response)
    status_line = f"HTTP {response.status_code} {response.reason_phrase}".strip()
    is_temporary = response.status_code >= 500
    return NotifierSendError(
        f"{exc} — {context}" if context else str(exc),
        reason=f"HTTP {response.status_code}",
        test_detail=f"{status_line} — {context}" if context else status_line,
        was_rejected=True,
        can_retry_now=is_temporary,
        can_retry_later=is_temporary,
    )


def _not_reached(exc: httpx.HTTPError) -> NotifierSendError:
    """A timeout or a network error: no answer, so another try may work."""
    # The type only: the message of a transport error can embed the full URL.
    kind = type(exc).__name__
    return NotifierSendError(
        str(exc),
        reason=kind,
        test_detail=f"Could not reach the destination ({kind})",
        was_rejected=False,
        can_retry_now=True,
        can_retry_later=True,
    )


@dataclass(frozen=True, slots=True)
class WebhookConfig:
    """Everything a ``WebhookNotifier`` needs, already validated.

    ``url`` is the *configured* target. It may be empty only when
    ``DEBUG_WEBHOOK_PATH`` is set, in which case the notifier delivers to
    the debug inbox instead.
    """

    url: str
    secret: str
    header_name: str = ""
    header_value: str = ""


class WebhookNotifier(EnvBuildableNotifier):
    """Send JSON payloads to a webhook URL with HMAC-SHA256 signature."""

    name = "webhook"

    def __init__(
        self,
        config: WebhookConfig,
        *,
        instance_label: str = "",
        display_name: str = "",
        owner_id: OwnerId | None = None,
    ) -> None:
        super().__init__(
            instance_label=instance_label, display_name=display_name, owner_id=owner_id,
        )
        # The debug inbox overrides the configured target. No env var
        # mutation — the effective URL is resolved once per instance.
        debug_url = debug_webhook_url()
        if debug_url:
            # At debug: a notifier is built at every start, reload, save and
            # retry. The start says it once at info (``main.amain``).
            log.debug("DEBUG_WEBHOOK_PATH set — using debug inbox")
        self._url = debug_url or config.url
        self._secret = config.secret
        self._header_name = config.header_name
        self._header_value = config.header_value

    @classmethod
    def env_config(cls, prefix: str = "", suffix: str = "") -> WebhookConfig:
        """Read and validate this backend's env vars.

        The target URL is not required when ``DEBUG_WEBHOOK_PATH`` is set,
        because delivery goes to the debug inbox. Error messages show the
        prefixed var name when a prefix is active.

        Raises:
            SystemExit: When a required var is missing.
        """
        config = WebhookConfig(
            url=_get_target_webhook_url(prefix, suffix),
            secret=_get_webhook_secret(prefix, suffix),
            header_name=_get_webhook_header_name(prefix, suffix),
            header_value=_get_webhook_header_value(prefix, suffix),
        )
        missing: list[str] = []
        if not config.url and not debug_webhook_url():
            missing.append(f"{prefix}TARGET_WEBHOOK_URL{suffix}" if prefix
                           else f"TARGET_WEBHOOK_URL{suffix}")
        if not config.secret:
            missing.append(f"{prefix}WEBHOOK_SECRET{suffix}" if prefix
                           else f"WEBHOOK_SECRET{suffix}")
        if missing:
            msg = f"Notifier {cls.name!r} requires env vars: {', '.join(missing)}"
            # Not logged as well: callers print or log the message, and Python prints
            # it if nothing catches the exit. Logging it too printed it twice in the CLI.
            raise SystemExit(msg)
        return config

    @classmethod
    def from_env(cls, prefix: str = "", suffix: str = "") -> Self:
        return cls(cls.env_config(prefix, suffix), instance_label=suffix)

    @staticmethod
    def required_env_vars() -> list[str]:
        return ["TARGET_WEBHOOK_URL", "WEBHOOK_SECRET"]

    @staticmethod
    def optional_env_vars() -> list[str]:
        return ["WEBHOOK_HEADER_NAME", "WEBHOOK_HEADER_VALUE"]

    @property
    def destination(self) -> str:
        return redact_url(self._url)

    @staticmethod
    def _dry_run_summary(payload: BaseModel) -> str:
        payload_data = payload.model_dump()
        data = payload_data.get("data")
        if isinstance(data, list):
            symbols = sorted(
                {
                    trade["symbol"]
                    for trade in data
                    if isinstance(trade, dict) and isinstance(trade.get("symbol"), str)
                }
            )
            return (
                f"{payload.__class__.__name__}(trade_count={len(data)}, "
                f"symbols={symbols})"
            )
        return payload.__class__.__name__

    def send(self, payload: BaseModel) -> None:
        body = payload.model_dump_json(indent=2)

        if not self._url:
            log.info("Webhook dry-run: %s", self._dry_run_summary(payload))
            log.debug(
                "Webhook payload (dry-run, redacted):\n%s",
                payload.model_dump_json(
                    indent=2,
                    exclude={"accountId", "acctAlias"},
                ),
            )
            return

        signature = hmac.new(
            self._secret.encode(), body.encode(), hashlib.sha256
        ).hexdigest()

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-Signature-256": f"sha256={signature}",
        }
        # Content-derived, stable across retries and re-sends of the same
        # trades — receivers deduplicate on it (delivery is at-least-once).
        delivery_id = getattr(payload, "deliveryId", None)
        if isinstance(delivery_id, str) and delivery_id:
            headers["X-Delivery-Id"] = delivery_id
        if self._header_name:
            headers[self._header_name] = self._header_value

        try:
            resp = httpx.post(
                self._url,
                content=body,
                headers=headers,
                timeout=_TIMEOUT,
                verify=get_tls_context(),
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise _rejected(exc) from exc
        except httpx.HTTPError as exc:
            raise _not_reached(exc) from exc
        if self.owner_id is None:
            log.info("Webhook sent — status %d", resp.status_code)
        else:
            log.info(
                "%s: webhook sent — status %d", describe_notifier(self), resp.status_code,
            )
