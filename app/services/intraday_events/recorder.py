"""KST range planning for the manual event recorder."""

from collections.abc import Iterator
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")


def plan_ranges(
    start: datetime, end: datetime, invoked_at: datetime
) -> Iterator[tuple[datetime, datetime]]:
    """Yield nonempty half-open KST ranges bounded by the invocation."""
    start = start.astimezone(KST)
    end = min(end, invoked_at).astimezone(KST)
    while start < end:
        midnight = datetime.combine(start.date() + timedelta(days=1), time.min, KST)
        stop = min(midnight, end)
        yield start, stop
        start = stop
