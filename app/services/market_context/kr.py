"""KR parts of the market-context reader (hk 8849).

Each part reads what is stored, and on a miss calls the existing collector/writer once:

* per-symbol investor flow  -> ``investor_flow_snapshots`` (Naver trend; insert missing dates)
* market investor flow      -> ``kr_market_investor_net`` (+ revisions; Naver daily trend)
* program trading           -> ``kr_program_trading_observations`` (Naver trendProgram)
* short / credit            -> ``kr_*_daily`` (Toss)

A daily KR value is known only after its session closed, so its event time is the session
close. A row that can be rewritten (``investor_flow_snapshots``) counts as known at its last
write, never at its first insert, so a later rewrite cannot leak into an earlier ``as_of``.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from typing import Any

import sqlalchemy as sa

from app.core.db import AsyncSessionLocal
from app.core.timezone import KST
from app.models.investor_flow_snapshot import InvestorFlowSnapshot
from app.models.kr_market_daily import KRMarketInvestorNet, KRMarketInvestorNetRevision
from app.models.kr_program_trading import KRProgramTradingObservation
from app.services.investor_flow_snapshots.builder import build_investor_flow_snapshots
from app.services.investor_flow_snapshots.repository import (
    InvestorFlowSnapshotsRepository,
)
from app.services.kr_market_daily.client import SOURCE as MARKET_SOURCE
from app.services.kr_market_daily.client import NaverMarketDailyClient
from app.services.kr_market_daily.collector import MARKETS
from app.services.kr_market_daily.reader import _effective_investor_rows
from app.services.kr_market_daily.store import insert_market_daily
from app.services.kr_program_trading.client import NaverProgramClient
from app.services.kr_program_trading.collector import (
    collect_bizdate,
    writable_observations,
)
from app.services.kr_program_trading.rows import VALUE_COLUMNS as PROGRAM_COLUMNS
from app.services.kr_program_trading.store import insert_observations
from app.services.kr_short_credit.reader import read_short_credit_as_of
from app.services.market_context.engine import (
    CalendarUnavailable,
    Observation,
    PartSpec,
    ProviderFetchError,
)
from app.services.market_events.session_calendar import (
    previous_trading_session,
    trading_session_status,
)
from app.services.naver_finance import fetch_investor_trends
from app.services.research_candles.session_segment import KRX_REGULAR, krx_equity_window

# The same collector+writer the latest-context route uses for short/credit.
from app.services.research_symbol_extras import _refresh_short_credit

_LOOKBACK_DAYS = 10
_FLOW_WINDOW_DAYS = 20  # same window as the scheduled job, so streak values agree
_NXT_CLOSE = dt.time(20, 0)
_REGULAR_CLOSE = dt.time(15, 30)
# Fields a single-symbol fetch cannot compute correctly: ranks are cross-sectional and
# streaks are cut off at the window. They are left NULL (unknown), never guessed.
_UNCOMPUTABLE_FLOW_FIELDS = dict.fromkeys(
    (
        "foreign_net_buy_rank",
        "foreign_net_sell_rank",
        "institution_net_buy_rank",
        "institution_net_sell_rank",
        "foreign_consecutive_buy_days",
        "foreign_consecutive_sell_days",
        "institution_consecutive_buy_days",
        "institution_consecutive_sell_days",
        "individual_consecutive_buy_days",
        "individual_consecutive_sell_days",
    )
)


def _plain(value: Any) -> str | None:
    if value is None:
        return None
    return format(value.normalize(), "f")


def session_close(day: dt.date, *, venue: str = "KRX") -> dt.datetime:
    """When a daily value of ``day`` can first exist (KRX regular close; NXT 20:00)."""
    if venue == "NXT":
        return dt.datetime.combine(day, _NXT_CLOSE, tzinfo=KST)
    window = krx_equity_window(day, KRX_REGULAR)
    if window is not None:
        return window[1]
    return dt.datetime.combine(day, _REGULAR_CLOSE, tzinfo=KST)


def expected_session(as_of: dt.datetime) -> dt.date:
    """The newest KRX session whose daily data should exist at ``as_of``."""
    day = as_of.astimezone(KST).date()
    status = trading_session_status("kr", day)
    if status == "unknown":
        raise CalendarUnavailable
    if status == "open" and as_of >= session_close(day):
        return day
    previous = previous_trading_session("kr", day)
    if previous is None:
        raise CalendarUnavailable
    return previous


def _fresh_by_date(
    items: Sequence[Observation], as_of: dt.datetime
) -> bool:  # any item reaches the expected session
    expected = expected_session(as_of)
    return any(o.key_date is not None and o.key_date >= expected for o in items)


def _both_markets_fresh(items: Sequence[Observation], as_of: dt.datetime) -> bool:
    expected = expected_session(as_of)
    covered = {
        o.data["market"]
        for o in items
        if o.key_date is not None and o.key_date >= expected
    }
    return set(MARKETS) <= covered


# --- per-symbol investor flow -------------------------------------------------------


async def _read_symbol_flow(symbol: str, as_of: dt.datetime) -> list[Observation]:
    day = as_of.astimezone(KST).date()
    async with AsyncSessionLocal() as db:
        rows = (
            (
                await db.execute(
                    sa.select(InvestorFlowSnapshot)
                    .where(
                        InvestorFlowSnapshot.market == "kr",
                        InvestorFlowSnapshot.symbol == symbol,
                        InvestorFlowSnapshot.snapshot_date <= day,
                    )
                    .order_by(InvestorFlowSnapshot.snapshot_date.desc())
                    .limit(_LOOKBACK_DAYS)
                )
            )
            .scalars()
            .all()
        )
    out: list[Observation] = []
    for row in rows:
        event = session_close(row.snapshot_date)
        if event > as_of:
            continue
        out.append(
            Observation(
                event_time=event,
                known_at=max(row.created_at, row.updated_at),
                key_date=row.snapshot_date,
                data={
                    "symbol": symbol,
                    "trade_date": row.snapshot_date.isoformat(),
                    "foreign_net": row.foreign_net,
                    "institution_net": row.institution_net,
                    "individual_net": row.individual_net,
                    "unit": "shares",
                    "source": row.source,
                    "first_received_at": row.created_at.isoformat(),
                    "last_written_at": row.updated_at.isoformat(),
                },
            )
        )
    return out


async def _fetch_symbol_flow(
    symbol: str, as_of: dt.datetime, on_send: Callable[[], None]
) -> None:
    del as_of  # the trend page returns the latest window; reads select the as_of date

    def fetcher(code: str, days: int):
        on_send()
        return fetch_investor_trends(code, days)

    built = await build_investor_flow_snapshots(
        symbols=[symbol], days=_FLOW_WINDOW_DAYS, fetcher=fetcher, concurrency=1
    )
    if not built.payloads:
        raise ProviderFetchError("NoRowsBuilt")
    async with AsyncSessionLocal.begin() as db:
        existing = set(
            (
                await db.execute(
                    sa.select(InvestorFlowSnapshot.snapshot_date).where(
                        InvestorFlowSnapshot.market == "kr",
                        InvestorFlowSnapshot.symbol == symbol,
                        InvestorFlowSnapshot.source == "naver_finance",
                    )
                )
            )
            .scalars()
            .all()
        )
        repo = InvestorFlowSnapshotsRepository(db)
        for payload in built.payloads:
            if payload.snapshot_date in existing:
                continue  # stored rows are never rewritten by a read-through
            await repo.upsert(payload.model_copy(update=_UNCOMPUTABLE_FLOW_FIELDS))


def symbol_flow_spec(symbol: str) -> PartSpec:
    async def read(as_of: dt.datetime) -> list[Observation]:
        return await _read_symbol_flow(symbol, as_of)

    async def fetch(as_of: dt.datetime, on_send: Callable[[], None]) -> None:
        await _fetch_symbol_flow(symbol, as_of, on_send)

    return PartSpec(
        name="symbol_investor_flow",
        source="investor_flow_snapshots",
        provider="naver",
        fetch_cost=1,
        read=read,
        fetch=fetch,
        is_fresh=_fresh_by_date,
        max_items=5,
    )


# --- market investor flow -----------------------------------------------------------


def _market_observation(
    market: str, day: dt.date, effective: list[dict[str, Any]]
) -> Observation:
    received = max(dt.datetime.fromisoformat(r["first_received_at"]) for r in effective)
    return Observation(
        event_time=session_close(day),
        known_at=received,
        key_date=day,
        data={
            "market": market,
            "trade_date": day.isoformat(),
            "groups": effective,
            "source": MARKET_SOURCE,
        },
    )


async def _read_market_flow(as_of: dt.datetime) -> list[Observation]:
    day = as_of.astimezone(KST).date()
    lo = day - dt.timedelta(days=_LOOKBACK_DAYS)
    async with AsyncSessionLocal() as db:
        base = (
            (
                await db.execute(
                    sa.select(KRMarketInvestorNet).where(
                        KRMarketInvestorNet.trade_date.between(lo, day)
                    )
                )
            )
            .scalars()
            .all()
        )
        revisions = (
            (
                await db.execute(
                    sa.select(KRMarketInvestorNetRevision).where(
                        KRMarketInvestorNetRevision.trade_date.between(lo, day)
                    )
                )
            )
            .scalars()
            .all()
        )
    groups: dict[tuple[str, dt.date], tuple[list[Any], list[Any]]] = defaultdict(
        lambda: ([], [])
    )
    for row in base:
        groups[(row.market, row.trade_date)][0].append(row)
    for row in revisions:
        groups[(row.market, row.trade_date)][1].append(row)
    out: list[Observation] = []
    for (market, trade_date), (base_rows, revision_rows) in groups.items():
        if session_close(trade_date) > as_of:
            continue
        known_base = [r for r in base_rows if r.first_received_at <= as_of]
        known_revisions = [r for r in revision_rows if r.first_received_at <= as_of]
        if known_base or known_revisions:
            effective = _effective_investor_rows(known_base, known_revisions)
            if effective.get(market):
                out.append(_market_observation(market, trade_date, effective[market]))
        if len(known_base) < len(base_rows) or len(known_revisions) < len(
            revision_rows
        ):
            effective = _effective_investor_rows(base_rows, revision_rows)
            if effective.get(market):
                late = _market_observation(market, trade_date, effective[market])
                if late.known_at > as_of:
                    out.append(late)
    return out


class _CountingMarketClient(NaverMarketDailyClient):
    def __init__(self, on_send: Callable[[], None]) -> None:
        super().__init__()
        self._on_send = on_send

    async def get_json(self, url, params, error):  # type: ignore[override]
        self._on_send()
        return await super().get_json(url, params, error)


async def _fetch_market_flow(as_of: dt.datetime, on_send: Callable[[], None]) -> None:
    target = expected_session(as_of)
    client = _CountingMarketClient(on_send)
    investors: list[dict[str, Any]] = []
    received = dt.datetime.now(dt.UTC)
    for market in MARKETS:
        rows = await client.fetch_investors(market, target)
        received = dt.datetime.now(dt.UTC)
        investors.extend(
            {
                **row,
                "market": market,
                "trade_date": target,
                "source": MARKET_SOURCE,
                "first_received_at": received,
            }
            for row in rows
        )
    if not investors:
        return  # the provider has no row for that date yet: nothing to store
    async with AsyncSessionLocal.begin() as db:
        await insert_market_daily(
            db, breadth=[], investors=investors, deposits=[], first_received_at=received
        )


def market_flow_spec() -> PartSpec:
    return PartSpec(
        name="market_investor_flow",
        source="kr_market_investor_net",
        provider="naver",
        fetch_cost=len(MARKETS),
        read=_read_market_flow,
        fetch=_fetch_market_flow,
        is_fresh=_both_markets_fresh,
        max_items=4,
    )


# --- program trading ----------------------------------------------------------------


def _program_data(row: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "market": row.market,
        "venue": row.venue,
        "trade_date": row.bizdate.isoformat(),
        "revision_seq": row.revision_seq,
        "basis": row.basis,
        "unit": row.amount_unit,
        "source": row.source,
        "first_received_at": row.first_received_at.isoformat(),
    }
    for column in PROGRAM_COLUMNS:
        data[column] = _plain(getattr(row, column))
    return data


async def _read_program(as_of: dt.datetime) -> list[Observation]:
    day = as_of.astimezone(KST).date()
    lo = day - dt.timedelta(days=_LOOKBACK_DAYS)
    async with AsyncSessionLocal() as db:
        rows = (
            (
                await db.execute(
                    sa.select(KRProgramTradingObservation)
                    .where(
                        KRProgramTradingObservation.period_type == "DATE",
                        KRProgramTradingObservation.bizdate.between(lo, day),
                    )
                    .order_by(
                        KRProgramTradingObservation.bizdate.desc(),
                        KRProgramTradingObservation.revision_seq.desc(),
                    )
                )
            )
            .scalars()
            .all()
        )
    series: dict[tuple[str, str, dt.date], list[Any]] = defaultdict(list)
    for row in rows:
        series[(row.market, row.venue, row.bizdate)].append(row)
    out: list[Observation] = []
    for (_market, venue, bizdate), revisions in series.items():
        event = session_close(bizdate, venue=venue)
        if event > as_of:
            continue
        known = next((r for r in revisions if r.first_received_at <= as_of), None)
        if known is not None:
            out.append(
                Observation(
                    event_time=event,
                    known_at=known.first_received_at,
                    key_date=bizdate,
                    data=_program_data(known),
                )
            )
        newest = revisions[0]
        if newest is not known and newest.first_received_at > as_of:
            out.append(
                Observation(
                    event_time=event,
                    known_at=newest.first_received_at,
                    key_date=bizdate,
                    data=_program_data(newest),
                )
            )
    return out


class _CountingProgramClient(NaverProgramClient):
    def __init__(self, on_send: Callable[[], None]) -> None:
        super().__init__()
        self._on_send = on_send

    async def fetch_page(self, **kwargs):  # type: ignore[override]
        self._on_send()
        return await super().fetch_page(**kwargs)


async def _fetch_program(as_of: dt.datetime, on_send: Callable[[], None]) -> None:
    target = expected_session(as_of)
    results = await collect_bizdate(
        _CountingProgramClient(on_send),
        bizdate=target,
        venues=("KRX",),
        periods=("DATE",),
    )
    for result in results:
        if result.status in {"error", "truncated", "failed_rows"}:
            raise ProviderFetchError(result.error_class or result.status)
    observations = writable_observations(results)
    if not observations:
        return
    async with AsyncSessionLocal.begin() as db:
        await insert_observations(
            db, observations, batch_id=f"readthrough-{uuid.uuid4().hex[:16]}"
        )


def program_trading_spec() -> PartSpec:
    return PartSpec(
        name="program_trading",
        source="kr_program_trading_observations",
        provider="naver",
        fetch_cost=2,
        read=_read_program,
        fetch=_fetch_program,
        is_fresh=_fresh_by_date,
        max_items=4,
    )


# --- short / credit -----------------------------------------------------------------


async def _read_short_credit(symbol: str, as_of: dt.datetime) -> list[Observation]:
    async with AsyncSessionLocal() as db:
        rows = await read_short_credit_as_of(db, symbol, as_of)
    return [
        Observation(
            event_time=row.provider_updated_at,
            known_at=row.first_received_at,
            key_date=row.trade_date,
            data={
                "symbol": symbol,
                "series": row.series,
                "trade_date": row.trade_date.isoformat(),
                "values": row.values,
                "null_reasons": row.null_reasons,
                "first_received_at": row.first_received_at.isoformat(),
            },
        )
        for row in rows
    ]


async def _fetch_short_credit(
    symbol: str, as_of: dt.datetime, on_send: Callable[[], None]
) -> None:
    del as_of  # the collector reads the newest page; reads select the as_of date
    error_class = await _refresh_short_credit(symbol, on_send)
    if error_class:
        raise ProviderFetchError(error_class)


def short_credit_spec(symbol: str) -> PartSpec:
    async def read(as_of: dt.datetime) -> list[Observation]:
        return await _read_short_credit(symbol, as_of)

    async def fetch(as_of: dt.datetime, on_send: Callable[[], None]) -> None:
        await _fetch_short_credit(symbol, as_of, on_send)

    return PartSpec(
        name="short_credit",
        source="toss",
        provider="toss",
        fetch_cost=3,
        read=read,
        fetch=fetch,
        is_fresh=_fresh_by_date,
        max_items=8,
    )
