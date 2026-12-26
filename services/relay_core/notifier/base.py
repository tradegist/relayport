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


class BaseNotifier(ABC):
    """Interface all notifier backends must implement.

    A notifier is constructed from an already-validated, typed config —
    its constructor never reads the environment. Two builders produce
    that config:

    * ``from_env()`` — the env-file path (``NOTIFIERS=…`` plus the
      backend's own vars). It MUST validate every var it needs and raise
      ``SystemExit`` with a descriptive message on misconfiguration;
      callers may surface that message directly (for example from
      ``validate_notifier_env()``).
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

    @property
    @abstractmethod
    def destination(self) -> str:
        """Where this instance delivers, redacted for logs and alert emails."""
        ...

    @abstractmethod
    def send(self, payload: BaseModel) -> None:
        """Deliver the notification. Raise on failure so callers can retry."""
        ...
