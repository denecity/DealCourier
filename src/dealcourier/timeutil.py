"""Time helpers.

Every datetime stored in the database is **naive UTC** — no tzinfo, always UTC.
The frontend relies on this: `parseUtc()` in static/js/utils.js appends a `Z`
to whatever the API returns before parsing. Keep the convention or fix both
ends together.

`datetime.utcnow()` is deprecated since Python 3.12 and slated for removal, so
`utc_now()` is the one place that produces "now" in the stored shape.
"""

from datetime import datetime, timezone


def utc_now() -> datetime:
    """Current UTC time as a naive datetime, matching what the DB stores."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_naive_utc(value: datetime | None) -> datetime | None:
    """Normalise a possibly tz-aware datetime into the stored naive-UTC shape."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)
