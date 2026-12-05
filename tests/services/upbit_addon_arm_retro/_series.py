"""Synthetic one minute series for the add-on arm retrospective tests."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.upbit_addon_arm_retro import rules

#: 15 minute aligned decision instant.
T0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
LAG = timedelta(seconds=180)
RECEIPT = timedelta(seconds=65)


def at(minute: int) -> datetime:
    return T0 + timedelta(minutes=minute)


def bar(
    minute: int,
    price: str | int = 80000,
    *,
    low: str | int | None = None,
    high: str | int | None = None,
    open_: str | int | None = None,
    close: str | int | None = None,
    receipt: timedelta = RECEIPT,
) -> rules.Bar:
    start = at(minute)
    opening = Decimal(str(price if open_ is None else open_))
    closing = Decimal(str(price if close is None else close))
    return rules.Bar(
        start,
        start + timedelta(minutes=1) + receipt,
        opening,
        Decimal(str(high)) if high is not None else max(opening, closing),
        Decimal(str(low)) if low is not None else min(opening, closing),
        closing,
    )


def series(
    minutes: range, price: str | int = 80000, **overrides: rules.Bar | None
) -> dict[datetime, rules.Bar]:
    """Flat bars over ``minutes``; ``m<n>=bar(...)`` replaces, ``None`` drops."""
    bars = {at(m): bar(m, price) for m in minutes}
    for key, value in overrides.items():
        minute = int(key.removeprefix("m"))
        if value is None:
            bars.pop(at(minute), None)
        else:
            bars[at(minute)] = value
    return bars


def window(
    end: int, *, evaluated: int | None = None, start: int = 0, decided: int = 0
) -> rules.Window:
    return rules.Window(
        decided_at=at(decided),
        start=at(start),
        end=at(end),
        evaluated_at=at(end + 3000 if evaluated is None else evaluated),
        lag=LAG,
    )


def plan(symbol: str = "KRW-SOL", **overrides: object) -> rules.CoinPlan:
    values: dict[str, object] = {
        "symbol": symbol,
        "amount_krw": Decimal("100000"),
        "recovery_line": Decimal("78700"),
        "first_zone": rules.Zone(Decimal("78000"), Decimal("78400")),
        "day_low": Decimal("73800"),
        "hold_off_line": Decimal("77800"),
    }
    values.update(overrides)
    return rules.CoinPlan(**values)  # type: ignore[arg-type]


BTC = plan(
    "KRW-BTC",
    recovery_line=Decimal("61600000"),
    first_zone=rules.Zone(Decimal("61100000"), Decimal("61300000")),
    day_low=Decimal("59351000"),
    hold_off_line=None,
)


def btc_series(minutes: range, **overrides: rules.Bar | None) -> dict:
    return series(minutes, 61000000, **overrides)
