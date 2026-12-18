"""Parsing of timestamps and of the ``since`` / ``until`` arguments.

Accepted forms:

* a date: ``2026-12-17`` (UTC midnight for ``since``; end of that day for
  ``until``)
* an ISO-8601 datetime: ``2026-12-17T14:03:00Z`` or with an offset
  (naive datetimes are taken as UTC)
* a relative expression: ``-2h``, ``-30m``, ``-7d``, ``-90s``, ``-1w``

Everything is normalised to a UTC ISO-8601 string with microsecond precision,
which is the format stored in the database, so string comparisons are safe.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

_RELATIVE_RE = re.compile(r"^(\d+)([smhdw])$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def format_utc(dt: datetime) -> str:
    """Canonical stored representation: UTC, microsecond precision, +00:00."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def parse_timestamp(value: str, *, end_of_day: bool = False) -> str:
    """Parse a single timestamp expression and return canonical UTC form."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp must be a non-empty string")
    raw = value.strip()

    # Relative expression, e.g. -2h. Allow a bare "-" or a leading "now"
    # prefix ("now-2h") for convenience.
    rel = raw[3:] if raw.startswith("now") and len(raw) > 3 else raw
    if rel.startswith("-"):
        match = _RELATIVE_RE.match(rel[1:])
        if match:
            amount = int(match.group(1))
            unit = match.group(2)
            dt = datetime.now(UTC) - timedelta(seconds=amount * _UNIT_SECONDS[unit])
            return format_utc(dt)
        raise ValueError(f"unrecognised relative time expression: {value!r}")

    # Date only: YYYY-MM-DD
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        day = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=UTC)
        if end_of_day:
            day = day + timedelta(days=1) - timedelta(microseconds=1)
        return format_utc(day)

    # ISO datetime (tolerate a trailing Z which fromisoformat may or may not
    # accept depending on Python version).
    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f"unrecognised timestamp: {value!r}") from exc
    return format_utc(dt)


def parse_since(value: str | None) -> str | None:
    if value is None:
        return None
    return parse_timestamp(value, end_of_day=False)


def parse_until(value: str | None) -> str | None:
    if value is None:
        return None
    return parse_timestamp(value, end_of_day=True)
