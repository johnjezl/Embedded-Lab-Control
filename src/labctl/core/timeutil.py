"""
Timestamps: stored in UTC, shown in local time (#63).

Everything labctl writes to the database is UTC, in the text layout
SQLite's ``CURRENT_TIMESTAMP`` uses (``YYYY-MM-DD HH:MM:SS[.ffffff]``), so
values written by Python and by SQLite compare and sort together. In
Python they are timezone-aware UTC datetimes; machine output (REST, MCP,
NDJSON) carries the offset, and people see local time with the zone
abbreviation, which keeps the repeated hour at a DST change unambiguous.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

UTC = timezone.utc
DB_FORMAT = "%Y-%m-%d %H:%M:%S.%f"


# Python 3.10's fromisoformat takes only 3- or 6-digit fractions and
# "+HH:MM" offsets: pad the fraction, and add the colon / expand "Z".
_FRACTION = re.compile(r"(\d{2}:\d{2}:\d{2})\.(\d{1,9})")
_OFFSET = re.compile(r"([+-]\d{2})(\d{2})$")


def _normalize(text: str) -> str:
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    text = _OFFSET.sub(r"\1:\2", text)
    return _FRACTION.sub(
        lambda m: f"{m.group(1)}.{(m.group(2) + '000000')[:6]}", text, count=1
    )


def now() -> datetime:
    """The current time, aware UTC."""
    return datetime.now(UTC)


def to_db_ms(dt: datetime) -> str:
    """:func:`to_db` to the millisecond (activity ``logged_at``)."""
    return to_db(dt)[:-3]


def to_db_s(dt: datetime) -> str:
    """:func:`to_db` to the second (``CURRENT_TIMESTAMP``'s precision, as
    status history rows are)."""
    return to_db(dt)[:19]


def to_db(dt: datetime) -> str:
    """``dt`` as stored: UTC, microseconds, no offset. A naive ``dt`` is
    taken to be UTC already."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    # DB_FORMAT, with the year always 4 digits (strftime gives "1" for
    # year 1), so stored times compare as text.
    return dt.isoformat(sep=" ", timespec="microseconds")


def from_db(value) -> Optional[datetime]:
    """A stored timestamp (or an ISO-8601 one, with or without an offset or
    ``Z``) as aware UTC; None for None or text that isn't a timestamp,
    including one whose UTC time is out of range (year 1 at +05:00). A
    value without an offset is UTC (as everything stored is)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = _normalize(str(value).strip())
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    try:
        return dt.astimezone(UTC)
    except OverflowError:  # before year 1 or after 9999 in UTC
        return None


def iso(dt: Optional[datetime]) -> Optional[str]:
    """``dt`` for machines: ISO-8601 UTC, microseconds, ``Z``."""
    if dt is None:
        return None
    return from_db(dt).isoformat(timespec="microseconds").replace("+00:00", "Z")


def local(dt: Optional[datetime], fmt: str = "%Y-%m-%d %H:%M:%S %Z") -> str:
    """``dt`` for people: local time with the zone abbreviation (UTC when
    local time is out of range, as year 1 is west of Greenwich)."""
    if dt is None:
        return "?"
    utc = from_db(dt)
    try:
        return utc.astimezone().strftime(fmt)
    except OverflowError:
        return utc.strftime(fmt)


def db_iso(value) -> Optional[str]:
    """A stored timestamp as :func:`iso` text (unchanged if unparseable)."""
    dt = from_db(value)
    return iso(dt) if dt is not None else value


def db_local(value, fmt: str = "%Y-%m-%d %H:%M:%S %Z") -> str:
    """A stored timestamp as :func:`local` text (unchanged if unparseable)."""
    dt = from_db(value)
    return local(dt, fmt) if dt is not None else ("" if value is None else str(value))
