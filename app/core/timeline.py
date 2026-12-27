"""Buckets of a chart over time: how long one is for a window, where each starts, and the empty ones."""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

# (the longest window in hours, bucket key, its name)
_TIMELINE_BUCKETS = (
    (1, "5min", "5 minutes"),
    (6, "30min", "30 minutes"),
    (24, "1hour", "1 hour"),
    (168, "6hour", "6 hours"),
    (720, "1day", "1 day"),
    (8760, "1week", "1 week"),
)
FIXED_BUCKETS = {
    "5min": timedelta(minutes=5),
    "30min": timedelta(minutes=30),
    "1hour": timedelta(hours=1),
    "6hour": timedelta(hours=6),
    "1day": timedelta(days=1),
}
LONGEST_BUCKET = "1month"
MAX_TIMELINE_POINTS = 200


def timeline_bucket(hours: int) -> tuple[str, str]:
    """(bucket key, its name) for a window; months past a year and for "All" (hours=0)."""
    for most, key, name in _TIMELINE_BUCKETS:
        if 0 < hours <= most:
            return key, name
    return LONGEST_BUCKET, "1 month"


def bucket_start(key: str, moment: datetime) -> datetime:
    """The start of the bucket `moment` is in, as the query's date_bin and date_trunc cut them:
    fixed buckets from midnight UTC, weeks from Monday, months from the 1st."""
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    if key == "1week":
        return midnight - timedelta(days=midnight.weekday())
    if key == "1month":
        return midnight.replace(day=1)
    size = FIXED_BUCKETS[key]
    return midnight + (moment - midnight) // size * size


def next_bucket(key: str, start: datetime) -> datetime:
    if key == "1week":
        return start + timedelta(weeks=1)
    if key == "1month":
        return (start + timedelta(days=31)).replace(day=1)
    return start + FIXED_BUCKETS[key]


def filled_timeline(
    counted: Iterable[tuple[datetime, int]],
    key: str,
    since: datetime | None,
    until: datetime,
) -> list[tuple[datetime, int]]:
    """(bucket start, count) of every bucket from the one `since` is in (None: the first counted) to
    `until`; nothing when nothing was counted."""
    counts = {
        (start if start.tzinfo else start.replace(tzinfo=UTC)): count
        for start, count in counted
    }
    if not counts:
        return []
    current = bucket_start(key, since) if since else min(counts)
    complete: list[tuple[datetime, int]] = []
    while current <= until and len(complete) < MAX_TIMELINE_POINTS:
        complete.append((current, counts.get(current, 0)))
        current = next_bucket(key, current)
    return complete
