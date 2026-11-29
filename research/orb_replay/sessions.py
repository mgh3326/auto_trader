"""Session dates from the XNYS calendar (``exchange_calendars``, as AT uses it).

Full holidays are absent from the calendar and are therefore skipped. Early-close
days are kept: the 09:30-10:00 window is unaffected by the 13:00 close.
"""

from __future__ import annotations

from datetime import date

PERIODS: dict[str, tuple[date, date]] = {
    "tuning": (date(2026, 6, 1), date(2026, 9, 30)),
    "validation": (date(2026, 10, 1), date(2026, 11, 27)),
}

SHADOW_START = date(2026, 12, 7)
# The historical planner output uses this name; it is not a registered CLI mode.
CONFIRMATORY_START = SHADOW_START


def xnys_sessions(start: date, end: date) -> list[date]:
    """Return the XNYS session dates in ``[start, end]`` inclusive, ascending."""
    if start > end:
        raise ValueError("start must not be after end")
    import exchange_calendars as xcals
    import pandas as pd

    calendar = xcals.get_calendar("XNYS")
    if start < calendar.first_session.date() or end > calendar.last_session.date():
        calendar = xcals.get_calendar(
            "XNYS",
            start=pd.Timestamp(start) - pd.Timedelta(days=1),
            end=pd.Timestamp(end) + pd.Timedelta(days=1),
        )
    index = calendar.sessions_in_range(pd.Timestamp(start), pd.Timestamp(end))
    return [stamp.date() for stamp in index]
