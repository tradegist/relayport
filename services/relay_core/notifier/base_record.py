"""What every stored notifier has, whatever its type."""

from dataclasses import dataclass
from typing import ClassVar, Literal, get_args

from pydantic import BaseModel

from relay_core.console_db.notifiers import RelayPortPause
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

# Every type of notifier the console can store. A new one is added here first:
# mypy then fails wherever it has no branch.
NotifierType = Literal["webhook", "google_sheet"]


def find_notifier_type(stored: str) -> NotifierType | None:
    """Return *stored* as a known type, or None."""
    for notifier_type in get_args(NotifierType):
        if stored == notifier_type:
            known: NotifierType = notifier_type
            return known
    return None


@dataclass(frozen=True, slots=True)
class TradeQueueSettings:
    """The stored settings of a notifier that concern the trade queue.

    The same values as the ``QueuedNotifier`` that is built from the record has.
    """

    # How long a trade that could not be written yet is kept, 0 to 30. With 0
    # the queue stores no trade of the notifier: each is sent directly.
    keep_unsent_days: int
    # Whether the last error of its owner's code is kept for them.
    saves_last_code_error: bool


@dataclass(frozen=True, slots=True)
class BaseNotifierRecord:
    """A stored notifier, fully typed, secrets included.

    Each type has a subclass that names its ``type`` and narrows
    ``settings`` and ``secrets`` to its own models.
    """

    # As stored in the ``type`` column of the console db.
    type: ClassVar[NotifierType]

    id: str
    # Whose notifier it is. It applies only to relays of the same owner.
    owner_id: OwnerId
    name: str
    enabled: bool
    # None = every relay of the same owner.
    relays: list[RelayId] | None
    settings: BaseModel
    secrets: BaseModel
    created_at: str
    updated_at: str
    # When it was last turned on, by its creation or a change. None when it never was.
    turned_on_at: str | None
    # None while it is on, and when its owner turned it off.
    relayport_pause: RelayPortPause | None

    @property
    def trade_queue_settings(self) -> TradeQueueSettings | None:
        """Its settings for the trade queue. None for a type that is no ``QueuedNotifier``.

        Not None for every record of a type that is one, also with 0 days.
        For what only reads about a notifier, such as the console's list and
        the jobs that run every minute: they build none. A type that is a
        ``QueuedNotifier`` overrides it.
        """
        return None


def relay_ids_from_stored(relays: list[str] | None) -> list[RelayId] | None:
    """Give a stored scope its type.

    The ids are not checked against the relays that run today: a relay
    taken out of RELAYS for a while stays in the scope of its notifiers.
    """
    return None if relays is None else [RelayId(relay_id) for relay_id in relays]
