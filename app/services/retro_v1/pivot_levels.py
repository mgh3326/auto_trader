"""``pivot_levels`` — confirmed swing highs/lows with their confirmation time (hk 8830).

Read-only. The rule is fixed in v1 (left 2, right 2, strict; see
``pivot_detection``). Bars come from the same stored sources ``get_bars`` reads:
``1h`` is the hk 8829 aggregation of the stored 1m rows (closed buckets only,
never a daily row) and ``1d`` is the stored daily table. Pivot windows never
cross a session segment (kr/us 1h), a hole or an incomplete bar; each such
suppression is stated as an unknown, never as "no pivot".

Daily ``confirmed_at`` is the moment the second right bar can no longer move
(``retro_symbol_events.bar_end``: KR 20:00 KST, US regular close, crypto the
next UTC midnight).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.market_events.session_calendar import (
    trading_session_status,
    trading_sessions_in_range,
)
from app.services.retro_v1 import aggregated_bars, daily_bars, session_windows
from app.services.retro_v1.envelope import (
    DEFAULT_LIMIT,
    MAX_SOURCE_ROWS,
    RetroReadError,
    Row,
    Unknowns,
    build_response,
    check_limit,
    check_span,
    check_symbol,
    dec,
    decode_cursor,
    guarded,
    iso,
    kst_window,
    params_digest,
    parse_date,
    read_snapshot,
    resolve_from,
)
from app.services.retro_v1.get_bars import _currency, closed_aggregated_bars
from app.services.retro_v1.market import (
    MarketInfo,
    normalize_symbol,
    select_market,
    symbol_for_market,
)
from app.services.retro_v1.pivot_detection import (
    LEFT,
    RIGHT,
    Detection,
    Pivot,
    PivotBar,
    detect_pivots,
)
from app.services.retro_v1.retro_symbol_events import bar_end, session_date

TIMEFRAMES: Final = ("1h", "1d")

_HOUR: Final = timedelta(hours=1)
#: Bars read around the requested window so its edge bars have all their
#: neighbours. A daily margin covers the longest exchange holiday run.
_DAILY_MARGIN: Final = timedelta(days=14)
_KST: Final = ZoneInfo("Asia/Seoul")
_ET: Final = ZoneInfo("America/New_York")

#: A series is (venue, session_segment); ``None`` segment for crypto and daily.
Series = tuple[str, str | None]


def _local_day(value: datetime, market: MarketInfo) -> date:
    zone = _KST if market.key == "kr" else _ET
    return value.astimezone(zone).date()


def _intraday_bars(
    closed: Sequence[aggregated_bars.AggBar], market: MarketInfo
) -> dict[Series, list[PivotBar]]:
    """Group closed 1h buckets by (venue, segment) as pivot bars.

    A bucket is complete when every minute is stored, or when the missing
    minutes are proven to have had no trade (``no_trade_minutes``). A kr/us
    bucket with missing minutes cannot be told apart from a collection gap, so
    it is incomplete.
    """
    cache: dict[tuple[str, str, date], session_windows.Window] = {}
    out: dict[Series, list[PivotBar]] = defaultdict(list)
    for bar in closed:
        complete = (
            bar.minutes_present >= bar.minutes_expected
            or bar.coverage_reason == aggregated_bars.NO_TRADE_MINUTES
        )
        ends_series = False
        if market.key != "crypto" and bar.session_segment is not None:
            day = _local_day(bar.start, market)
            key = (market.key, bar.session_segment, day)
            if key not in cache:
                cache[key] = session_windows.session_window(
                    market.key, bar.session_segment, day
                )
            window_end = cache[key].end
            ends_series = window_end is not None and bar.end >= window_end
        out[(bar.venue or "", bar.session_segment)].append(
            PivotBar(
                start=bar.start,
                end=bar.end,
                high=bar.high,
                low=bar.low,
                complete=complete,
                ends_series=ends_series,
            )
        )
    for series in out.values():
        series.sort(key=lambda b: b.start)
    return out


def _intraday_follows(a: PivotBar, b: PivotBar) -> bool:
    return a.end == b.start


def _daily_follows(
    market: MarketInfo, days: Sequence[date]
) -> tuple[Callable[[PivotBar, PivotBar], bool], bool]:
    """``follows`` for daily bars by exchange session, and whether the calendar
    could classify the range (``False`` -> no daily bar follows another)."""
    if not days:
        return (lambda a, b: False), True
    first, last = min(days), max(days)
    if market.key == "crypto":
        sessions = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    else:
        calendar = "kr" if market.key == "kr" else "us"
        if "unknown" in (
            trading_session_status(calendar, first),
            trading_session_status(calendar, last),
        ):
            return (lambda a, b: False), False
        sessions = trading_sessions_in_range(calendar, first, last)
    ordinal = {day: index for index, day in enumerate(sessions)}

    def follows(a: PivotBar, b: PivotBar) -> bool:
        da, db = session_date(a.start, market), session_date(b.start, market)
        return da in ordinal and db in ordinal and ordinal[db] - ordinal[da] == 1

    return follows, True


def _daily_series(
    bars: Sequence[daily_bars.Bar], market: MarketInfo, as_of: datetime
) -> dict[Series, list[PivotBar]]:
    """Closed daily bars per venue. A bar whose end is unknown or not yet
    reached is not a closed bar and is left out."""
    out: dict[Series, list[PivotBar]] = defaultdict(list)
    for bar in bars:
        end = bar_end(session_date(bar.time, market), market)
        if end is None or end > as_of:
            continue
        usable = None not in (bar.open, bar.high, bar.low, bar.close)
        out[(bar.venue or "", None)].append(
            PivotBar(
                start=bar.time,
                end=end,
                high=bar.high if usable else None,
                low=bar.low if usable else None,
                complete=usable,
            )
        )
    for series in out.values():
        series.sort(key=lambda b: b.start)
    return out


def _order(pivot: Pivot, series: Series) -> tuple[Any, ...]:
    return (
        pivot.bar.start,
        series[0],
        series[1] or "",
        0 if pivot.kind == "high" else 1,
    )


def pivot_row(
    pivot: Pivot,
    series: Series,
    *,
    symbol: str,
    market: MarketInfo,
    tf: str,
) -> Row:
    venue, segment = series
    row: dict[str, Any] = {
        "symbol": symbol,
        "market": market.key,
        "tf": tf,
        "kind": pivot.kind,
        "bar_time": iso(pivot.bar.start),
        "price": dec(pivot.price),
        "currency": _currency(market, symbol),
        "venue": venue or None,
        "confirmed_at": iso(pivot.confirmed_at),
        "provisional": pivot.provisional,
    }
    if segment is not None:
        row["session_segment"] = segment
    if pivot.provisional:
        # No confirmation exists yet: the null is not an absent value.
        row["missing_reason"] = "not_applicable"
    return row, {}


def _collect(
    per_series: dict[Series, list[PivotBar]],
    follows: Callable[[PivotBar, PivotBar], bool],
    *,
    live: Callable[[Series, list[PivotBar]], bool],
    in_range: Callable[[PivotBar], bool],
    unknowns: Unknowns,
) -> tuple[list[tuple[Pivot, Series]], list[tuple[Pivot, Series]]]:
    confirmed: list[tuple[Pivot, Series]] = []
    provisional: list[tuple[Pivot, Series]] = []
    incomplete = holes = False
    for series, bars in per_series.items():
        detection: Detection = detect_pivots(
            bars, follows=follows, live=live(series, bars)
        )
        confirmed += [(p, series) for p in detection.pivots if in_range(p.bar)]
        provisional += [(p, series) for p in detection.provisional if in_range(p.bar)]
        incomplete = incomplete or any(
            in_range(b) for b in detection.incomplete_centres
        )
        holes = holes or any(in_range(b) for b in detection.holes_after)
    if incomplete:
        unknowns.note("data", "incomplete_evidence")
    if holes:
        unknowns.note("data", "missing_data")
    return confirmed, provisional


async def read_pivot_levels(
    session: AsyncSession,
    *,
    symbol: str,
    tf: str,
    to: Any,
    from_: Any = None,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    market: str | None = None,
    include_provisional: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    """Contract ``pivot_levels``; ``from`` is accepted as ``from_`` or ``**{"from": d}``."""
    start = resolve_from(from_, extra)
    end = parse_date(to)
    check_span(start, end)
    check_limit(limit)
    if tf not in TIMEFRAMES or not isinstance(include_provisional, bool):
        raise RetroReadError("validation_error")
    clean = symbol_for_market(check_symbol(symbol), market)
    market_info = select_market(clean, market)
    normalized = normalize_symbol(clean, market_info)
    lo, hi = kst_window(start, end)
    unknowns = Unknowns()
    as_of = datetime.now(UTC)

    digest_values: dict[str, object] = {
        "symbol": normalized,
        "tf": tf,
        "start": start,
        "end": end,
        "provisional": include_provisional,
    }
    if market is not None:
        digest_values["market"] = market_info.key
    digest = params_digest(**digest_values)
    offset = decode_cursor(cursor, digest)

    confirmed: list[tuple[Pivot, Series]] = []
    provisional: list[tuple[Pivot, Series]] = []
    data_as_of: datetime | None = None
    total_known = True

    if tf == "1h":
        # LEFT/RIGHT bars either side of the window, so its edge bars are judged
        # against real neighbours.
        read_lo, read_hi = lo - LEFT * _HOUR, hi + RIGHT * _HOUR
        async with read_snapshot(session):
            closed, truncated = await closed_aggregated_bars(
                session,
                unknowns,
                market_info,
                "1h",
                normalized,
                read_lo,
                read_hi,
                as_of,
            )
        if closed is None:
            total_known = False
        else:
            total_known = not truncated
            per_series = _intraday_bars(closed, market_info)
            data_as_of = max((bar.end for bar in closed), default=None)

            def live(series: Series, bars: list[PivotBar]) -> bool:
                last = bars[-1]
                return not last.ends_series and as_of - last.end < 2 * _HOUR

            confirmed, provisional = _collect(
                per_series,
                _intraday_follows,
                live=live,
                in_range=lambda bar: lo <= bar.start < hi,
                unknowns=unknowns,
            )
    else:
        if not daily_bars.supports(market_info, "1d"):
            unknowns.note("data", "unsupported")
            total_known = False
        else:
            async with read_snapshot(session):

                async def read() -> list[daily_bars.Bar]:
                    return await daily_bars.load_bars(
                        session,
                        market_info,
                        "1d",
                        [normalized],
                        lo=lo - _DAILY_MARGIN,
                        hi=hi + _DAILY_MARGIN,
                        cap=MAX_SOURCE_ROWS,
                    )

                stored, ok = await guarded(session, unknowns, "data", read, [])
            if not ok:
                total_known = False
            else:
                if len(stored) >= MAX_SOURCE_ROWS:
                    unknowns.note("data", "incomplete_evidence")
                    total_known = False
                per_series = _daily_series(stored, market_info, as_of)
                days = [
                    session_date(bar.start, market_info)
                    for bars in per_series.values()
                    for bar in bars
                ]
                follows, classified = _daily_follows(market_info, days)
                if not classified:
                    unknowns.note("calendar", "unavailable")
                data_as_of = max(
                    (bar.end for bars in per_series.values() for bar in bars),
                    default=None,
                )
                confirmed, provisional = _collect(
                    per_series,
                    follows,
                    live=lambda series, bars: True,
                    in_range=lambda bar: (
                        start <= session_date(bar.start, market_info) <= end
                    ),
                    unknowns=unknowns,
                )

    confirmed.sort(key=lambda item: _order(*item))
    provisional.sort(key=lambda item: _order(*item))
    chosen = confirmed + (provisional if include_provisional else [])
    rows = [
        pivot_row(pivot, series, symbol=normalized, market=market_info, tf=tf)
        for pivot, series in chosen
    ]
    return build_response(
        as_of=as_of,
        data_as_of=data_as_of,
        rows=rows,
        total=len(rows) if total_known else None,
        limit=limit,
        cursor=cursor,
        digest=digest,
        offset=offset,
        unknowns=unknowns,
    )
