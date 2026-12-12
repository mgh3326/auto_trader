"""``get_bars`` — stored bars with source, venue and adjusted flag per row."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.fillwire_chart import client as fillwire_chart
from app.services.retro_v1 import aggregated_bars, daily_bars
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
from app.services.retro_v1.market import (
    MarketInfo,
    normalize_symbol,
    select_market,
    symbol_for_market,
)

TIMEFRAMES = ("1m", "5m", "15m", "60m", "1h", "4h", "1d")


def _currency(market: MarketInfo, symbol: str) -> str:
    if market.key != "crypto":
        return market.currency
    quote = symbol.split("-", 1)[0] if "-" in symbol else ""
    return quote or "quote_unknown"


def bar_row(bar: daily_bars.Bar, market: MarketInfo) -> Row:
    """One bar. A source or adjusted flag the table cannot state is null + reason."""
    # Stored daily OHLC of US/crypto is raw (US keeps adj_close in its own
    # column and crypto has no corporate actions). The KR table does not record
    # how its provider adjusted the series, so the flag is unknown there.
    adjusted: bool | None = None if market.key == "kr" else False
    hints: dict[str, str] = {}
    missing: str | None = None
    if adjusted is None:
        hints["adjusted"] = "unavailable"
        missing = "unavailable"
    if bar.source is None:
        hints["source"] = "unavailable"
        missing = "unavailable"
    row = {
        "symbol": bar.symbol,
        "market": market.key,
        "time": iso(bar.time),
        "open_price": dec(bar.open),
        "high_price": dec(bar.high),
        "low_price": dec(bar.low),
        "close_price": dec(bar.close),
        "quantity": dec(bar.volume),
        "currency": _currency(market, bar.symbol),
        "unit": market.quantity_unit,
        "source": bar.source,
        "venue": bar.venue,
        "adjusted": adjusted,
        "missing_reason": missing,
        # Bars are stored provider data, not a broker fill or order readback.
        "basis": "inference",
    }
    if bar.minute is not None:
        _add_minute_fields(row, bar.minute)
    if bar.crypto_minute is not None:
        _add_crypto_receipt(row, bar.crypto_minute)
    return row, hints


def _add_crypto_receipt(
    row: dict[str, Any], receipt: daily_bars.CryptoMinuteReceipt
) -> None:
    """First receipt of a crypto 1m bar (hk 6701 ``source_event_at``).

    The key is present only when the stored page receipt is known; a bar without
    it, or one whose stored time has no zone, states ``unavailable`` instead of
    borrowing another time or a null value.
    """
    first = iso(receipt.source_event_at)
    if first is not None:
        row["first_received_at"] = first
    else:
        row["first_received_reason"] = "unavailable"


def _add_minute_fields(row: dict[str, Any], minute: daily_bars.MinuteExtras) -> None:
    """Optional research-table fields of a kr/us 1m bar (omitted, never null).

    A value the table stored as NULL (KR: no proven per-bar value) is never
    reported as 0: the key is absent and ``value_reason`` says why. The receipt
    time is only a first receipt for non-backfill batches.
    """
    if minute.session_segment is not None:
        row["session_segment"] = minute.session_segment
    if minute.value is not None:
        row["value"] = dec(minute.value)
    else:
        row["value_reason"] = "unavailable"
    if minute.first_received_at is not None:
        row["first_received_at"] = iso(minute.first_received_at)
    else:
        row["first_received_reason"] = "unavailable"
    if minute.revised_at is not None:
        row["revised_at"] = iso(minute.revised_at)
    if minute.krx_official_close is not None:
        row["krx_official_close"] = dec(minute.krx_official_close)


async def _fillwire_window(
    market_info: MarketInfo,
    tf: str,
    symbol: str,
    lo: datetime,
    hi: datetime,
    unknowns: Unknowns,
) -> list[daily_bars.Bar]:
    """Bars the fillwire chart API serves for ``[lo, hi)``, or ``[]`` (hk 7491).

    kr/us 1m stays on the research tables: fillwire carries no session segment,
    first-receipt or auction-revision fields, so a served window would drop
    evidence the DB read keeps. A served window must lie inside ``[lo, hi)``
    with unique ``(time, venue)`` keys; it is returned in the stored order
    (time, then venue). Anything else falls back to the DB.
    """
    if not fillwire_chart.fillwire_chart_enabled():
        return []
    if not daily_bars.supports(market_info, tf):
        return []
    if daily_bars.has_minute_extras(market_info, tf):
        return []
    try:
        served = await fillwire_chart.fetch_bars(
            market=market_info.key,
            symbol=symbol,
            timeframe=tf,
            limit=MAX_SOURCE_ROWS,
            start=lo,
            end=hi,
        )
        if any(not (lo <= bar.time < hi) for bar in served):
            raise fillwire_chart.FillwireChartError("bad_response")
        keys = [(bar.time, bar.venue or "") for bar in served]
        if len(set(keys)) != len(keys):
            raise fillwire_chart.FillwireChartError("bad_response")
    except fillwire_chart.FillwireChartError:
        unknowns.note("chart", "unavailable")
        return []
    ordered = sorted(served, key=lambda bar: (bar.time, bar.venue or ""))
    # fillwire carries no stored page receipt: a served crypto 1m bar is
    # ``unavailable``, never a receipt copied from somewhere else (hk 6701).
    receipt = daily_bars.has_crypto_receipt(market_info, tf)
    return [
        daily_bars.Bar(
            symbol=symbol,
            time=bar.time,
            open=bar.open,
            high=bar.high,
            low=bar.low,
            close=bar.close,
            volume=bar.volume,
            venue=bar.venue,
            source=bar.source,
            crypto_minute=(
                daily_bars.CryptoMinuteReceipt(source_event_at=None)
                if receipt
                else None
            ),
        )
        for bar in ordered
    ]


async def _read_db_bars(
    session: AsyncSession,
    unknowns: Unknowns,
    market_info: MarketInfo,
    tf: str,
    normalized: str,
    lo: datetime,
    hi: datetime,
) -> tuple[list[daily_bars.Bar], int | None]:
    """The stored-bar read (unchanged by hk 7491): ``(bars, total)``."""
    bars: list[daily_bars.Bar] = []
    total: int | None = None
    async with read_snapshot(session):
        if not daily_bars.supports(market_info, tf):
            unknowns.note("data", "unsupported")
        else:

            async def read() -> list[daily_bars.Bar]:
                return await daily_bars.load_bars(
                    session,
                    market_info,
                    tf,
                    [normalized],
                    lo=lo,
                    hi=hi,
                    cap=MAX_SOURCE_ROWS,
                )

            bars, ok = await guarded(session, unknowns, "data", read, [])
            if ok and len(bars) >= MAX_SOURCE_ROWS:
                unknowns.note("data", "incomplete_evidence")
            elif ok:
                total = len(bars)
            # Crypto has no coverage table: an empty window is not an empty
            # success, the same unknown the research-table path reports (hk 6244).
            if ok and not bars and market_info.key == "crypto":
                unknowns.note("data", "missing_data")
            if ok and daily_bars.has_minute_extras(market_info, tf):

                async def coverage() -> datetime | None:
                    return await daily_bars.earliest_minute_time(
                        session, market_info, normalized
                    )

                earliest, covered = await guarded(
                    session, unknowns, "data", coverage, None
                )
                # The research minute tables only start where the collector did
                # and hold a capped symbol set: a symbol it never stored, or a
                # window starting before its first bar, is not an empty success.
                if covered and (earliest is None or lo < earliest):
                    unknowns.note("data", "missing_data")
    return bars, total


def agg_bar_row(bar: aggregated_bars.AggBar, market: MarketInfo) -> Row:
    """One aggregated bar (hk 8829); a null is explained by ``missing_reason``."""
    adjusted: bool | None = None if market.key == "kr" else False
    hints: dict[str, str] = {}
    missing: str | None = None
    if adjusted is None:
        hints["adjusted"] = "unavailable"
        missing = "unavailable"
    if bar.source is None:
        reason = "source_mixed" if bar.source_mixed else "unavailable"
        hints["source"] = reason
        missing = missing or reason
    if bar.volume is None:
        hints["quantity"] = "unavailable"
        missing = missing or "unavailable"
    row: dict[str, Any] = {
        "symbol": bar.symbol,
        "market": market.key,
        "time": iso(bar.start),
        "open_price": dec(bar.open),
        "high_price": dec(bar.high),
        "low_price": dec(bar.low),
        "close_price": dec(bar.close),
        "quantity": dec(bar.volume),
        "currency": _currency(market, bar.symbol),
        "unit": market.quantity_unit,
        "source": bar.source,
        "venue": bar.venue,
        "adjusted": adjusted,
        "missing_reason": missing,
        "basis": "inference",
        "minutes_expected": bar.minutes_expected,
        "minutes_present": bar.minutes_present,
    }
    if bar.session_segment is not None:
        row["session_segment"] = bar.session_segment
    if bar.value is not None:
        row["value"] = dec(bar.value)
    else:
        row["value_reason"] = "unavailable"
    if bar.coverage_reason is not None:
        row["coverage_reason"] = bar.coverage_reason
    return row, hints


async def closed_aggregated_bars(
    session: AsyncSession,
    unknowns: Unknowns,
    market_info: MarketInfo,
    tf: str,
    normalized: str,
    lo: datetime,
    hi: datetime,
    as_of: datetime,
) -> tuple[list[aggregated_bars.AggBar] | None, bool]:
    """Closed 15m/1h/4h buckets starting in ``[lo, hi)``: ``(bars, truncated)``.

    Must run inside ``read_snapshot``. ``bars`` is ``None`` when the minute read
    failed (the unknown is already noted). Shared by ``get_bars`` and the
    ``pivot_levels`` reader (hk 8830), which must see the same bars.
    """
    size = timedelta(minutes=aggregated_bars.AGGREGATED_TIMEFRAMES[tf])
    # A bucket starting before ``hi`` may run past it; read its minutes too.
    load_hi = hi + size
    cap = aggregated_bars.MINUTE_ROW_CAP

    async def read() -> list[daily_bars.Bar]:
        return await daily_bars.load_bars(
            session, market_info, "1m", [normalized], lo=lo, hi=load_hi, cap=cap
        )

    minutes, ok = await guarded(session, unknowns, "data", read, [])
    if not ok:
        return None, False
    truncated = len(minutes) >= cap
    if truncated:
        unknowns.note("data", "incomplete_evidence")
    # Same coverage unknowns as the 1m path (hk 6244).
    if not minutes and market_info.key == "crypto":
        unknowns.note("data", "missing_data")
    if daily_bars.has_minute_extras(market_info, "1m"):

        async def earliest() -> datetime | None:
            return await daily_bars.earliest_minute_time(
                session, market_info, normalized
            )

        first, covered = await guarded(session, unknowns, "data", earliest, None)
        if covered and (first is None or lo < first):
            unknowns.note("data", "missing_data")
    aggregation = aggregated_bars.aggregate_minutes(minutes, market_info.key, tf)
    if aggregation.unaligned_minutes:
        # No stored session start (US day market / unknown segment).
        unknowns.note("data", "unsupported")
    loaded_until = max(bar.time for bar in minutes) if truncated and minutes else None
    closed = aggregated_bars.select_closed(
        aggregation.bars, lo=lo, hi=hi, as_of=as_of, loaded_until=loaded_until
    )
    ranges: list[tuple[datetime, datetime]] | None = None
    if market_info.key == "crypto" and any(
        aggregated_bars.needs_coverage(bar) for bar in closed
    ):

        async def coverage() -> list[tuple[datetime, datetime]]:
            return await aggregated_bars.load_upbit_coverage(
                session, normalized, lo=lo, hi=load_hi, as_of=as_of
            )

        ranges_read, ranges_ok = await guarded(
            session, unknowns, "coverage", coverage, []
        )
        ranges = ranges_read if ranges_ok else None
    closed = aggregated_bars.apply_coverage(closed, market_info.key, ranges)
    return closed, truncated


async def _read_aggregated(
    session: AsyncSession,
    unknowns: Unknowns,
    market_info: MarketInfo,
    tf: str,
    normalized: str,
    lo: datetime,
    hi: datetime,
    as_of: datetime,
) -> tuple[list[Row], int | None, datetime | None]:
    """15m/1h/4h from the stored 1m rows: ``(rows, total, data_as_of)``."""
    rows: list[Row] = []
    total: int | None = None
    data_as_of: datetime | None = None
    async with read_snapshot(session):
        closed, truncated = await closed_aggregated_bars(
            session, unknowns, market_info, tf, normalized, lo, hi, as_of
        )
        if closed is None:
            return rows, total, data_as_of
        rows = [agg_bar_row(bar, market_info) for bar in closed]
        if not truncated:
            total = len(rows)
        data_as_of = max((bar.start for bar in closed), default=None)
    return rows, total, data_as_of


async def read_get_bars(
    session: AsyncSession,
    *,
    symbol: str,
    tf: str,
    to: Any,
    from_: Any = None,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    market: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Contract ``get_bars``; ``from`` is accepted as ``from_`` or ``**{"from": d}``."""
    start = resolve_from(from_, extra)
    end = parse_date(to)
    check_span(start, end)
    check_limit(limit)
    if tf not in TIMEFRAMES:
        raise RetroReadError("validation_error")
    clean = symbol_for_market(check_symbol(symbol), market)
    market_info = select_market(clean, market)
    normalized = normalize_symbol(clean, market_info)
    lo, hi = kst_window(start, end)
    unknowns = Unknowns()
    as_of = datetime.now(UTC)

    # hk 7491: fillwire first when its gate is on. The served source is part of
    # the cursor digest only when the gate is on, so disabled cursors and output
    # are unchanged; a continuation that lands on another source fails as an
    # invalid cursor instead of silently re-slicing a different row population.
    gate_on = fillwire_chart.fillwire_chart_enabled()
    chart_bars = await _fillwire_window(market_info, tf, normalized, lo, hi, unknowns)

    digest_values = {"symbol": normalized, "tf": tf, "start": start, "end": end}
    if market is not None:
        digest_values["market"] = market_info.key
    if gate_on:
        digest_values["source"] = "fillwire" if chart_bars else "db"
    digest = params_digest(**digest_values)
    offset = decode_cursor(cursor, digest)

    if tf in aggregated_bars.AGGREGATED_TIMEFRAMES:
        agg_rows, agg_total, agg_as_of = await _read_aggregated(
            session, unknowns, market_info, tf, normalized, lo, hi, as_of
        )
        return build_response(
            as_of=as_of,
            data_as_of=agg_as_of,
            rows=agg_rows,
            total=agg_total,
            limit=limit,
            cursor=cursor,
            digest=digest,
            offset=offset,
            unknowns=unknowns,
        )

    bars: list[daily_bars.Bar]
    total: int | None
    if chart_bars:
        bars = chart_bars
        total = len(bars) if len(bars) < MAX_SOURCE_ROWS else None
        if total is None:
            unknowns.note("data", "incomplete_evidence")
    else:
        bars, total = await _read_db_bars(
            session, unknowns, market_info, tf, normalized, lo, hi
        )

    rows = [bar_row(bar, market_info) for bar in bars]
    data_as_of = max((bar.time for bar in bars), default=None)
    return build_response(
        as_of=as_of,
        data_as_of=data_as_of,
        rows=rows,
        total=total,
        limit=limit,
        cursor=cursor,
        digest=digest,
        offset=offset,
        unknowns=unknowns,
    )
