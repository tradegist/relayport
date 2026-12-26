"""Request bodies of the notifier endpoints, validated by their ``type``."""

from pydantic import TypeAdapter, ValidationError

from ..api import validation_error
from ..models import NotifierCreate, NotifierPatch

_CREATE_ADAPTER: TypeAdapter[NotifierCreate] = TypeAdapter(NotifierCreate)

_PATCH_ADAPTER: TypeAdapter[NotifierPatch] = TypeAdapter(NotifierPatch)


def parse_create(data: object) -> NotifierCreate:
    """Raises ``ApiError`` (400) when *data* is not a notifier to create."""
    try:
        return _CREATE_ADAPTER.validate_python(data)
    except ValidationError as exc:
        raise validation_error(exc, union_key="type") from None


def parse_patch(data: object) -> NotifierPatch:
    """Raises ``ApiError`` (400) when *data* is not a patch of a notifier."""
    try:
        return _PATCH_ADAPTER.validate_python(data)
    except ValidationError as exc:
        raise validation_error(exc, union_key="type") from None
