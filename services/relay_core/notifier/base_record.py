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


def relay_ids_from_stored(relays: list[str] | None) -> list[RelayId] | None:
    """Give a stored scope its type.

    The ids are not checked against the relays that run today: a relay
    taken out of RELAYS for a while stays in the scope of its notifiers.
    """
    return None if relays is None else [RelayId(relay_id) for relay_id in relays]
