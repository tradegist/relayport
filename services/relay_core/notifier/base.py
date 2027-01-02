"""Base class for all notifier backends."""

from abc import ABC, abstractmethod
from typing import Self

from pydantic import BaseModel

from relay_core.owner_id import OwnerId


def describe_notifier(notifier: "BaseNotifier") -> str:
    """How log lines name *notifier*: its type and, when the web console built it, its id.

    The id leads back to the notifier and its URL in the web console
    (``/console/notifiers/<id>``). The operator-given name is left out: it
    is free text.
    """
    kind = type(notifier).__name__
    return kind if notifier.owner_id is None else f"{kind} {notifier.instance_label}"


class NotifierSendError(Exception):
    """A notifier could not deliver, and says itself whether to try again.

    ``send()`` raises it for every failure the backend understands. The
    dispatch code reads the two flags and never looks at the backend's own
    errors. Any other exception that leaves ``send()`` is unexpected: it is
    not tried again, at once or later.

    The message is the full text, for the logs and alert emails of an
    env-built notifier. It names the destination only as ``redact_url()``
    writes it, and the backend puts no secret of the notifier in it. It can
    hold what the destination answered, as it came, so for a console-built
    one only ``reason`` is shown.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        test_detail: str,
        was_rejected: bool,
        can_retry_now: bool,
        can_retry_later: bool,
    ) -> None:
        """
        Args:
            message: The full text. Names the destination only redacted
                (``redact_url``).
            reason: A few words, safe to store and display (``HTTP 503``).
            test_detail: What a test delivery tells the user. Never holds
                the destination or a secret.
            was_rejected: True when the destination answered and refused,
                False when it gave no answer.
            can_retry_now: Another attempt within the same dispatch can
                help (``NOTIFY_RETRIES``).
            can_retry_later: Sending the payload again minutes or hours
                later can help (the listener's backoff, the delivery retry
                worker).
        """
        super().__init__(message)
        self.reason = reason
        self.test_detail = test_detail
        self.was_rejected = was_rejected
        self.can_retry_now = can_retry_now
        self.can_retry_later = can_retry_later


class BaseNotifier(ABC):
    """Interface all notifier backends must implement.

    A notifier is constructed from an already-validated, typed config —
    its constructor never reads the environment. Two builders produce
    that config:

    * ``EnvBuildableNotifier.from_env()`` — the env-file path, for the
      backends that can be configured there.
    * the console db (``relay_core.notifier.records``),
      which validates through Pydantic models at the API boundary.
    """

    name: str

    def __init__(
        self,
        *,
        instance_label: str = "",
        display_name: str = "",
        owner_id: OwnerId | None = None,
    ) -> None:
        """Record how this instance is identified in alerts, and whose it is.

        Args:
            instance_label: Distinguishes instances of one backend in the
                alert cooldown key — the env suffix (``"_2"``) for
                env-built notifiers, the store id for console-built ones.
            display_name: Operator-given name (console-built notifiers
                only). Empty for env-built notifiers.
            owner_id: The owner of a console-built notifier. ``notify()``
                sends to it only for a relay of the same owner. None for
                an env-built notifier, which nobody owns.
        """
        self.instance_label = instance_label
        self.display_name = display_name
        self.owner_id = owner_id

    @property
    @abstractmethod
    def destination(self) -> str:
        """Where this instance delivers, redacted for logs and alert emails."""
        ...

    @abstractmethod
    def send(self, payload: BaseModel) -> None:
        """Deliver the notification.

        Raises:
            NotifierSendError: When it was not delivered. The error says
                whether the caller should try again.
        """
        ...


class EnvBuildableNotifier(BaseNotifier):
    """A notifier that can also be configured in env files.

    ``NOTIFIERS=…`` names it, and it reads its own vars. ``from_env()`` MUST
    validate every var it needs and raise ``SystemExit`` with a descriptive
    message on misconfiguration; callers may surface that message directly
    (for example from ``validate_notifier_env()``).
    """

    @classmethod
    @abstractmethod
    def from_env(cls, prefix: str = "", suffix: str = "") -> Self:
        """Build an instance from env vars.

        Args:
            prefix: Relay-specific prefix (e.g. ``"IBKR_"``).  Each var is
                    tried as ``{prefix}{var}{suffix}`` first, falling back
                    to ``{var}{suffix}`` when the prefixed version is unset.
            suffix: Multi-instance suffix (e.g. ``"_2"``).

        Raises:
            SystemExit: When a required var is missing or invalid.
        """
        ...

    @staticmethod
    @abstractmethod
    def required_env_vars() -> list[str]:
        """Env vars that must be set for ``from_env()`` to succeed."""
        ...

    @staticmethod
    def optional_env_vars() -> list[str]:
        """Env vars ``from_env()`` reads but does not require."""
        return []
