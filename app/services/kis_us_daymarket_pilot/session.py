"""US day-market session window for the P6 pilot.

The window is the Toss US market calendar ``dayMarket`` window intersected with
the hard KST bound 10:00-17:30 of the same KST date. An unavailable calendar,
a closed day or an empty intersection means no window: the pilot refuses.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from app.services.brokers.toss.market_calendar import (
    TossMarketCalendar,
    TossUsMarketDay,
    get_toss_market_calendar,
)
from app.services.kis_us_daymarket_pilot.limits import (
    CANCEL_MARGIN,
    ENTRY_CANCEL_MARGIN,
    ENTRY_MARGIN,
    HARD_CLOSE_KST,
    HARD_OPEN_KST,
    NEW_ORDER_MARGIN,
)

KST = timezone(timedelta(hours=9))


@dataclass(frozen=True, slots=True)
class DayMarketWindow:
    opens: datetime
    closes: datetime

    @property
    def entry_cutoff(self) -> datetime:
        return self.closes - ENTRY_MARGIN

    @property
    def entry_cancel_cutoff(self) -> datetime:
        return self.closes - ENTRY_CANCEL_MARGIN

    def accepts_entry(self, moment: datetime) -> bool:
        return self.opens <= moment.astimezone(KST) < self.entry_cutoff

    @property
    def new_order_cutoff(self) -> datetime:
        return self.closes - NEW_ORDER_MARGIN

    @property
    def cancel_cutoff(self) -> datetime:
        return self.closes - CANCEL_MARGIN

    def accepts_new_order(self, moment: datetime) -> bool:
        return self.opens <= moment.astimezone(KST) < self.new_order_cutoff

    def contains(self, moment: datetime) -> bool:
        return self.opens <= moment.astimezone(KST) < self.closes


def window_for(
    calendar: TossMarketCalendar | None, kst_date: date
) -> DayMarketWindow | None:
    """Intersect every Toss dayMarket window with the hard KST bound."""
    if calendar is None:
        return None
    hard_open = datetime.combine(kst_date, HARD_OPEN_KST, tzinfo=KST)
    hard_close = datetime.combine(kst_date, HARD_CLOSE_KST, tzinfo=KST)
    found: list[DayMarketWindow] = []
    for day in calendar.days:
        if not isinstance(day, TossUsMarketDay) or day.day_market is None:
            continue
        opens = max(day.day_market.start.astimezone(KST), hard_open)
        closes = min(day.day_market.end.astimezone(KST), hard_close)
        if opens < closes:
            found.append(DayMarketWindow(opens=opens, closes=closes))
    if len(found) != 1:
        # Zero is a closed day; more than one would be an ambiguous calendar.
        return None
    return found[0]


async def current_window(now: datetime) -> DayMarketWindow | None:
    if now.utcoffset() is None:
        raise ValueError("P6 requires a timezone-aware clock")
    local = now.astimezone(KST)
    return window_for(await get_toss_market_calendar("us", local.date()), local.date())
