"""Vectorised US session labels, equal to ``session_segment_of("us", "NASD", t)``.

The corpus has ~494M rows, so a per-row Python call is out. The windows are
resolved once per ET trading day (XNYS regular bounds, early closes honoured)
and applied with array comparisons. A test pins equality with the scalar
function, including early closes, DST edges, holidays and weekends.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from app.services.market_events.session_calendar import regular_session_bounds
from app.services.research_candles.session_segment import (
    UNKNOWN,
    US_POST,
    US_PRE,
    US_REGULAR,
)

ET = ZoneInfo("America/New_York")
PRE_OPEN_MIN = 4 * 60
POST_CLOSE_MIN = 20 * 60


@lru_cache(maxsize=4096)
def _day_bounds(day: date) -> tuple[int, int] | None:
    """(regular open, regular close) as ET minutes of day, or None off-session."""
    bounds = regular_session_bounds("us", day)
    if bounds is None:
        return None
    opens, closes = (b.astimezone(ET) for b in bounds)
    return opens.hour * 60 + opens.minute, closes.hour * 60 + closes.minute


def us_segments(times: Sequence[datetime]) -> list[str]:
    """Labels for tz-aware bar START instants (minute-aligned)."""
    if not len(times):
        return []
    local = pd.DatetimeIndex(times).tz_convert(ET)
    minutes = (local.hour * 60 + local.minute).to_numpy()
    days = np.asarray(local.date)
    table = {d: _day_bounds(d) for d in set(days.tolist())}
    open_min = np.array(
        [(table[d][0] if table[d] else -1) for d in days.tolist()], dtype=np.int64
    )
    close_min = np.array(
        [(table[d][1] if table[d] else -1) for d in days.tolist()], dtype=np.int64
    )
    session = open_min >= 0
    labels = np.full(len(minutes), UNKNOWN, dtype=object)
    labels[session & (minutes >= PRE_OPEN_MIN) & (minutes < open_min)] = US_PRE
    labels[session & (minutes >= open_min) & (minutes < close_min)] = US_REGULAR
    labels[session & (minutes >= close_min) & (minutes < POST_CLOSE_MIN)] = US_POST
    return labels.tolist()
