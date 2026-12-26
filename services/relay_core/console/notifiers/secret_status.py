"""What the API reveals about a stored secret."""

from ..models import SecretStatus

# A hint shows the last characters of a stored secret so the operator can
# tell which one is set. Only for secrets long enough that four characters
# do not meaningfully help guess the rest.
_HINT_MIN_SECRET_LENGTH = 16

_HINT_LENGTH = 4


def to_secret_status(value: str | None) -> SecretStatus:
    if not value:
        return SecretStatus(isSet=False, hint=None)
    hint = value[-_HINT_LENGTH:] if len(value) >= _HINT_MIN_SECRET_LENGTH else None
    return SecretStatus(isSet=True, hint=hint)
