"""Dates in the cells of a Google Sheet.

Google has no type for a date: a date is a number, the days since 1899-12-30,
and the format of its cell shows it as one. A date that is sent as text stays
text, which a sheet cannot sort or calculate with as a date.
"""

import re
from datetime import UTC, datetime, timedelta

from relay_core.user_code_sandbox.reply import Cell

# Only whole ISO dates, as RelayPort and the brokers write them. A looser
# reading takes "7", "2026" or the name of an instrument for a date.
_ISO_DATE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:T(?:[01][0-9]|2[0-3]):[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})?)?"
)
_DAY_ZERO = datetime(1899, 12, 30, tzinfo=UTC)


def convert_iso_date(cell: Cell) -> Cell:
    """Return *cell* as Google's number for a date, if it is the text of one.

    ``YYYY-MM-DD``, with or without ``THH:MM:SS``. The number is in UTC: a
    time without an offset is taken as UTC, like every timestamp of RelayPort.
    Anything else is returned as it is, a day that does not exist included.
    """
    if not isinstance(cell, str) or _ISO_DATE.fullmatch(cell) is None:
        return cell
    try:
        moment = datetime.fromisoformat(cell)
        moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    except (ValueError, OverflowError):
        # Shaped like a date and not one, such as "2026-02-30": it stays text.
        return cell
    if moment < _DAY_ZERO:
        return cell
    return (moment - _DAY_ZERO) / timedelta(days=1)
