"""Point-in-time KRX regular closes shared by decision consumers."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any, Literal

from app.services.kr_session_replay.model import KRX, MinuteBar, OfficialClose
from app.services.kr_session_replay.segments import at_kst, kst
from app.services.level_plans.rules import Bar
from app.services.retro_v1.daily_bars import is_first_receipt_batch

REGULAR_OPEN = time(9)
AUCTION_START = time(15, 30)
AUCTION_AVAILABLE = time(15, 31)
AUCTION_PROVISIONAL = "auction_bar_provisional"
OFFICIAL_DAILY = "official_daily"
CloseBasis = Literal["auction_bar_provisional", "official_daily"]


@dataclass(frozen=True, slots=True)
class DecisionClose:
    bar: Bar
    observed_at: datetime
    turnover: Decimal | None
    basis: CloseBasis


def decision_close(
    minutes: Sequence[MinuteBar],
    day: date,
    decision_at: datetime,
    official: OfficialClose | None = None,
) -> tuple[DecisionClose | None, dict[str, Any]]:
    """Resolve a session close using evidence available at the decision."""
    if decision_at < at_kst(day, AUCTION_AVAILABLE):
        return None, {"today_bar": "auction_minute_not_closed"}
    regular: list[tuple[MinuteBar, tuple]] = []
    auction: tuple[MinuteBar, tuple] | None = None
    late_rows = 0
    for bar in minutes:
        local = kst(bar.start)
        if (
            bar.venue != KRX
            or local.date() != day
            or not is_first_receipt_batch(bar.batch_id)
        ):
            continue
        if (
            not (REGULAR_OPEN <= local.time() <= AUCTION_START)
            or bar.start >= decision_at
        ):
            continue
        if bar.retrieved_at > decision_at:
            late_rows += 1
            continue
        values = bar.known_at(decision_at)
        if values[4] <= 0:
            continue
        if local.time() == AUCTION_START:
            auction = (bar, values)
        else:
            regular.append((bar, values))
    readiness: dict[str, Any] = {
        "regular_rows_known": len(regular),
        "rows_received_after_decision": late_rows,
    }
    # Official facts are append-only. Require the decision to follow receipt.
    if official is not None and official.first_received_at < decision_at:
        prices = (official.open, official.high, official.low, official.close)
        if all(
            value is not None and value.is_finite() and value > 0 for value in prices
        ):
            o, h, low, c = prices
            assert o is not None and h is not None and low is not None and c is not None
            return DecisionClose(
                Bar(
                    datetime.combine(day, time(0), tzinfo=UTC),
                    o,
                    h,
                    low,
                    c,
                    official.volume,
                    OFFICIAL_DAILY,
                ),
                official.first_received_at,
                official.turnover,
                OFFICIAL_DAILY,
            ), {
                **readiness,
                "today_bar": "official_daily",
                "close_basis": OFFICIAL_DAILY,
            }

    if auction is None:
        readiness["today_bar"] = "auction_close_not_known_at_decision"
        return None, readiness
    rows = sorted([*regular, auction], key=lambda item: item[0].start)
    closing_bar, closing = auction
    readiness["today_bar"] = "rebuilt_from_minutes"
    readiness["close_basis"] = AUCTION_PROVISIONAL
    readiness["auction_basis"] = (
        "auction_revision" if closing[5] == "revision" else "unrevised_auction_bar"
    )
    readiness["auction_revised_after_decision"] = (
        closing_bar.revised_at is not None and closing_bar.revised_at > decision_at
    )
    bar = Bar(
        time=datetime.combine(day, time(0), tzinfo=UTC),
        open=rows[0][1][0],
        high=max(values[1] for _, values in rows),
        low=min(values[2] for _, values in rows),
        close=closing[3],
        volume=sum((values[4] for _, values in rows), Decimal(0)),
        close_basis=AUCTION_PROVISIONAL,
    )
    observed_at = max(
        max(row.retrieved_at, row.revised_at)
        if values[5] == "revision" and row.revised_at
        else row.retrieved_at
        for row, values in rows
    )
    return DecisionClose(bar, observed_at, None, AUCTION_PROVISIONAL), readiness
