"""hk 7360: SELECT-only reads for the US premarket forward record.

Every function here runs a read. Nothing in this module writes, commits or
calls a broker. Each read is bounded by the decision time (``first_received_at``
and ``retrieved_at`` no later than the decision) so a late run never sees data
the live recorder could not have seen.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.us_premarket_forward import rules

_EVENT_LOOKBACK_DAYS = 7
_SEC_FORMS = ("8-K", "8-K/A")
_ITEM_2_02 = re.compile(r"^2\.02$")


@dataclass(frozen=True)
class MomentumRow:
    symbol: str
    snapshot_at: datetime
    rank: int
    change_rate: Decimal | None
    source: str


@dataclass(frozen=True)
class ScreenerRow:
    symbol: str
    change_rate: Decimal | None
    computed_at: datetime


_MOMENTUM_SQL = text(
    """
    SELECT symbol, snapshot_at, rank, change_rate, source
      FROM invest_momentum_event_snapshots
     WHERE market = 'us'
       AND trading_date = :day
       AND snapshot_at <= :decision
       AND first_received_at <= :decision
       AND source <> ALL(:excluded_sources)
    """
)

_SCREENER_DATE_SQL = text(
    """
    SELECT max(snapshot_date)
      FROM invest_screener_snapshots
     WHERE market = 'us'
       AND snapshot_date <= :day
       AND computed_at <= :decision
    """
)

_SCREENER_SQL = text(
    """
    SELECT symbol, change_rate, computed_at
      FROM invest_screener_snapshots
     WHERE market = 'us'
       AND snapshot_date = :snapshot_date
       AND computed_at <= :decision
     ORDER BY daily_turnover DESC NULLS LAST, symbol
     LIMIT :top_n
    """
)

_EVENTS_SQL = text(
    """
    SELECT source, source_event_id, symbol, event_date, published_at,
           published_precision, first_received_at, raw_payload_json
      FROM market_events
     WHERE market = 'us'
       AND symbol = ANY(:symbols)
       AND event_date BETWEEN :from_date AND :to_date
       AND (
            (source = 'benzinga' AND category = 'earnings')
         OR (source = 'sec' AND category = 'disclosure'
             AND raw_payload_json->>'form' = ANY(:sec_forms))
       )
    """
)

_REVISED_SQL = text(
    """
    SELECT DISTINCT source, source_event_id
      FROM market_event_revisions
     WHERE observed_at > :decision
       AND source = ANY(:sources)
       AND source_event_id = ANY(:event_ids)
    """
)

_ENTRY_BARS_SQL = text(
    """
    SELECT symbol, time_utc, venue, session_segment, close, retrieved_at
      FROM research.us_candles_1m
     WHERE symbol = ANY(:symbols)
       AND session_segment = :segment
       AND time_utc >= :window_start
       AND time_utc < :decision
       AND retrieved_at <= :decision
    """
)

_LABEL_BARS_SQL = text(
    """
    SELECT symbol, time_utc, venue, session_segment, close, retrieved_at
      FROM research.us_candles_1m
     WHERE symbol = ANY(:symbols)
       AND session_segment = :segment
       AND time_utc >= :start
       AND time_utc <= :end
    """
)


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _aware(value: object) -> datetime | None:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return value.astimezone(UTC)


async def momentum_rows(
    session: AsyncSession, *, day: date, decision: datetime
) -> list[MomentumRow]:
    result = await session.execute(
        _MOMENTUM_SQL,
        {
            "day": day,
            "decision": decision,
            "excluded_sources": sorted(rules.BENZINGA_REACTION_SOURCES),
        },
    )
    rows: list[MomentumRow] = []
    for symbol, snapshot_at, rank, change_rate, source in result.all():
        at = _aware(snapshot_at)
        if at is None:
            continue
        rows.append(
            MomentumRow(
                symbol=str(symbol),
                snapshot_at=at,
                rank=int(rank),
                change_rate=_decimal(change_rate),
                source=str(source),
            )
        )
    return rows


async def screener_rows(
    session: AsyncSession, *, day: date, decision: datetime
) -> list[ScreenerRow]:
    snapshot_date = (
        await session.execute(_SCREENER_DATE_SQL, {"day": day, "decision": decision})
    ).scalar_one_or_none()
    if snapshot_date is None:
        return []
    result = await session.execute(
        _SCREENER_SQL,
        {
            "snapshot_date": snapshot_date,
            "decision": decision,
            "top_n": rules.SCREENER_TOP_N,
        },
    )
    rows: list[ScreenerRow] = []
    for symbol, change_rate, computed_at in result.all():
        at = _aware(computed_at)
        if at is None:
            continue
        rows.append(
            ScreenerRow(
                symbol=str(symbol), change_rate=_decimal(change_rate), computed_at=at
            )
        )
    return rows


def _has_item_2_02(raw: object) -> bool:
    if not isinstance(raw, dict):
        return False
    items = raw.get("items")
    if not isinstance(items, str):
        return False
    return any(_ITEM_2_02.match(part.strip()) for part in items.split(","))


def _event_fact(row: Any) -> rules.EventFact | None:
    """Map one market_events row to an EventFact, or None when it is not an event.

    Benzinga earnings: the release instant is the provider clock (``time`` in the
    raw row) read in America/New_York, through the hk 7300 mapping. ``dmh`` and
    unknown times stay ``release_time_unknown``. SEC 8-K: the acceptance time
    (``published_at``, second precision) is the release instant, and only an
    Item 2.02 filing counts.
    """
    (
        source,
        source_event_id,
        symbol,
        event_date,
        published_at,
        precision,
        received,
        raw,
    ) = row
    provider: str
    known_at: datetime | None
    if source == "benzinga":
        from research.us_earnings_gap.events import benzinga_known_at

        provider = rules.EVENT_BENZINGA_EARNINGS
        raw_time = raw.get("time") if isinstance(raw, dict) else None
        if event_date is None:
            known_at = None
        else:
            known_at, _reason = benzinga_known_at(event_date, raw_time)
    elif source == "sec":
        if not _has_item_2_02(raw):
            return None
        provider = rules.EVENT_SEC_8K_2_02
        known_at = _aware(published_at) if precision == "second" else None
    else:
        return None
    return rules.EventFact(
        provider=provider,
        source_event_id=str(source_event_id),
        symbol=str(symbol),
        known_at=known_at,
        first_received_at=_aware(received),
        revised_after_decision=False,
    )


async def event_facts(
    session: AsyncSession,
    *,
    symbols: Iterable[str],
    day: date,
    decision: datetime,
) -> list[rules.EventFact]:
    symbol_list = sorted(set(symbols))
    if not symbol_list:
        return []
    result = await session.execute(
        _EVENTS_SQL,
        {
            "symbols": symbol_list,
            "from_date": day - timedelta(days=_EVENT_LOOKBACK_DAYS),
            "to_date": day,
            "sec_forms": list(_SEC_FORMS),
        },
    )
    pairs: list[tuple[str, rules.EventFact]] = []
    for row in result.all():
        fact = _event_fact(row)
        if fact is not None:
            pairs.append((str(row[0]), fact))
    if not pairs:
        return []
    revised = await session.execute(
        _REVISED_SQL,
        {
            "decision": decision,
            "sources": ["benzinga", "sec"],
            "event_ids": sorted({fact.source_event_id for _, fact in pairs}),
        },
    )
    revised_ids = {(str(s), str(e)) for s, e in revised.all()}
    return [
        rules.EventFact(
            provider=fact.provider,
            source_event_id=fact.source_event_id,
            symbol=fact.symbol,
            known_at=fact.known_at,
            first_received_at=fact.first_received_at,
            revised_after_decision=(source, fact.source_event_id) in revised_ids,
        )
        for source, fact in pairs
    ]


def _bar(row: Any) -> rules.Bar | None:
    symbol, time_utc, venue, segment, close, retrieved = row
    start = _aware(time_utc)
    received = _aware(retrieved)
    price = _decimal(close)
    if start is None or received is None or price is None:
        return None
    return rules.Bar(
        symbol=str(symbol),
        start=start,
        venue=str(venue),
        segment=str(segment),
        close=price,
        retrieved_at=received,
    )


async def entry_bars(
    session: AsyncSession,
    *,
    symbols: Iterable[str],
    segment: str,
    decision: datetime,
) -> dict[str, list[rules.Bar]]:
    """Bars that could be the entry: starting in the window before the decision."""
    symbol_list = sorted(set(symbols))
    if not symbol_list:
        return {}
    window_start = decision - rules.ENTRY_MAX_BAR_AGE - timedelta(minutes=1)
    result = await session.execute(
        _ENTRY_BARS_SQL,
        {
            "symbols": symbol_list,
            "segment": segment,
            "window_start": window_start,
            "decision": decision,
        },
    )
    grouped: dict[str, list[rules.Bar]] = {}
    for row in result.all():
        bar = _bar(row)
        if bar is not None:
            grouped.setdefault(bar.symbol, []).append(bar)
    return grouped


async def label_bars(
    session: AsyncSession,
    *,
    symbols: Iterable[str],
    segment: str,
    start: datetime,
    end: datetime,
) -> dict[str, list[rules.Bar]]:
    symbol_list = sorted(set(symbols))
    if not symbol_list:
        return {}
    result = await session.execute(
        _LABEL_BARS_SQL,
        {"symbols": symbol_list, "segment": segment, "start": start, "end": end},
    )
    grouped: dict[str, list[rules.Bar]] = {}
    for row in result.all():
        bar = _bar(row)
        if bar is not None:
            grouped.setdefault(bar.symbol, []).append(bar)
    return grouped


@dataclass(frozen=True)
class RecordedSignal:
    signal_id: UUID
    decision_at: datetime
    session_segment: str
    symbol: str
    entry_venue: str | None
    entry_bar_at: datetime | None
    entry_price: Decimal | None


_SIGNALS_FOR_DAY_SQL = text(
    """
    SELECT signal_id, decision_at, session_segment, symbol, entry_venue,
           entry_bar_at, entry_price
      FROM research.us_premarket_forward_signals
     WHERE session_date = :day
       AND strategy_version = :version
     ORDER BY decision_at, symbol, arm
    """
)

_LABELED_SQL = text(
    """
    SELECT l.signal_id, l.horizon
      FROM research.us_premarket_forward_labels l
      JOIN research.us_premarket_forward_signals s USING (signal_id)
     WHERE s.session_date = :day
       AND s.strategy_version = :version
    """
)


async def recorded_signals(
    session: AsyncSession, *, day: date, version: str
) -> list[RecordedSignal]:
    result = await session.execute(
        _SIGNALS_FOR_DAY_SQL, {"day": day, "version": version}
    )
    out: list[RecordedSignal] = []
    for signal_id, at, segment, symbol, venue, entry_at, price in result.all():
        decided = _aware(at)
        if decided is None:
            continue
        out.append(
            RecordedSignal(
                signal_id=signal_id,
                decision_at=decided,
                session_segment=str(segment),
                symbol=str(symbol),
                entry_venue=None if venue is None else str(venue),
                entry_bar_at=_aware(entry_at),
                entry_price=_decimal(price),
            )
        )
    return out


async def labeled_horizons(
    session: AsyncSession, *, day: date, version: str
) -> set[tuple[UUID, str]]:
    result = await session.execute(_LABELED_SQL, {"day": day, "version": version})
    return {(signal_id, str(horizon)) for signal_id, horizon in result.all()}


def pool_symbols(
    momentum: Iterable[MomentumRow], screener: Iterable[ScreenerRow]
) -> dict[str, list[str]]:
    """Candidate symbol -> the sources that named it (sorted, stable)."""
    names: dict[str, set[str]] = {}
    for row in momentum:
        names.setdefault(row.symbol, set()).add(row.source)
    for row in screener:
        names.setdefault(row.symbol, set()).add("screener_snapshot")
    return {symbol: sorted(sources) for symbol, sources in names.items()}
