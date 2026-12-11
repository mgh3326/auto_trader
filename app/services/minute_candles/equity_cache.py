"""Closed equity cache-fill metadata for legacy chart writers."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.services.research_candles.session_segment import (
    session_segment_of,
    us_session_date,
)


def legacy_batch() -> tuple[datetime, str]:
    # These cache fills have no response-page receipt. Mark them as backfill
    # so consumers never treat the write-time clock as live receipt evidence.
    return datetime.now(UTC), f"backfill-legacy-minute-{uuid4().hex}"


def legacy_metadata(
    time: datetime, market: str, venue: str, source: str, batch: tuple[datetime, str]
) -> dict[str, object]:
    day = (
        time.astimezone(ZoneInfo("Asia/Seoul")).date()
        if market == "kr"
        else us_session_date(time)
    )
    return {
        ("session_date_kst" if market == "kr" else "session_date"): day,
        "session_segment": (
            "UNKNOWN" if source == "TOSS" else session_segment_of(market, venue, time)
        ),
        "source": source,
        "retrieved_at": batch[0],
        "batch_id": batch[1],
    }


def is_closed_for_legacy_write(time: datetime, received_at: datetime) -> bool:
    return time + timedelta(seconds=70) <= received_at
