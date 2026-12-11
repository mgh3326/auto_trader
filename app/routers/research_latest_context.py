"""On-demand context reads for a single equity symbol."""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query

from app.core.db import AsyncSessionLocal
from app.core.timezone import KST, today_kst
from app.mcp_server.tooling.analysis_tool_handlers import get_disclosures_impl
from app.mcp_server.tooling.fundamentals._news import handle_get_news
from app.mcp_server.tooling.kr_flow_signals import handle_get_kr_flow_signals
from app.schemas.research_latest_context import LatestContextPart, LatestResearchContext
from app.services.kr_market_daily.reader import read_latest_investor_context
from app.services.market_events.expected_sources import expected_sources_for_date
from app.services.market_events.freshness_service import MarketEventsFreshnessService
from app.services.market_events.query_service import MarketEventsQueryService
from app.services.research_symbol_extras import read_symbol_extras

router = APIRouter(prefix="/trading", tags=["research-minutes-latest"])
_CALENDAR_CATEGORIES = {
    "earnings",
    "dividend",
    "corporate_event",
    "split",
    "merger_acquisition",
}
_CALENDAR_COVERAGE_CATEGORIES = {"earnings", "disclosure"}


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _latest_time(values: list[Any]) -> datetime | None:
    parsed = [stamp for value in values if (stamp := _as_datetime(value))]
    return max(parsed) if parsed else None


def _part(
    status: str,
    *,
    source: str | list[str],
    basis_time: datetime | None = None,
    items: list[dict[str, Any]] | None = None,
    error_class: str | None = None,
) -> LatestContextPart:
    return LatestContextPart(
        status=status,
        items=items or [],
        error_class=error_class,
        source=source,
        basis_time=basis_time,
    )


async def _news(symbol: str, market: str) -> tuple[LatestContextPart, int]:
    source = "naver" if market == "kr" else "finnhub"
    try:
        result = await handle_get_news(symbol, market=market, limit=10)
        items = result.get("news") or []
        attempts = int(result.get("provider_attempts") or 0)
        failed = result.get("symbol_state") in {"fetch_failed", "stale_copy"} or bool(
            result.get("degraded")
        )
        basis_time = _latest_time(
            [item.get("first_received_at") for item in items]
            + [result.get("fetched_at")]
        )
        if failed:
            return (
                _part(
                    "stale" if items else "not_confirmed",
                    source=source,
                    basis_time=basis_time,
                    items=items,
                    error_class=result.get("error_class")
                    or result.get("fetch_error")
                    or "ProviderError",
                ),
                attempts,
            )
        return (
            _part(
                "ok" if items else "confirmed_none",
                source=source,
                basis_time=basis_time,
                items=items,
            ),
            attempts,
        )
    except Exception as exc:  # provider/service boundary; expose class only
        return (
            _part("not_confirmed", source=source, error_class=type(exc).__name__),
            0,
        )


async def _disclosures(symbol: str, market: str) -> tuple[LatestContextPart, int]:
    source = "dart"
    if market != "kr":
        return _part("unsupported", source=source), 0
    try:
        result = await get_disclosures_impl(symbol, days=30, limit=20)
        items = result.get("filings") or []
        attempts = int(result.get("provider_attempts") or 0)
        if not result.get("success"):
            error_class = "ProviderError" if result.get("error") else "Unavailable"
            return await _stored_disclosures(symbol, attempts, error_class)
        return (
            _part(
                "ok" if items else "confirmed_none",
                source=source,
                basis_time=_latest_time(
                    [item.get("first_received_at") for item in items]
                ),
                items=items,
            ),
            attempts,
        )
    except Exception as exc:
        return await _stored_disclosures(symbol, 0, type(exc).__name__)


async def _stored_disclosures(
    symbol: str, attempts: int, error_class: str
) -> tuple[LatestContextPart, int]:
    try:
        async with AsyncSessionLocal() as db:
            result = await MarketEventsQueryService(db).list_for_range(
                today_kst() - timedelta(days=30),
                today_kst(),
                market="kr",
                source="dart",
                symbol=symbol,
            )
        events = [
            event
            for event in result.events
            if event.category in {"disclosure", "earnings"}
            and event.source == "dart"
            and event.symbol == symbol
        ]
        items = [event.model_dump(mode="json") for event in events]
        return (
            _part(
                "stale" if items else "not_confirmed",
                source="dart",
                basis_time=_latest_time(
                    [event.first_received_at or event.updated_at for event in events]
                ),
                items=items,
                error_class=error_class,
            ),
            attempts,
        )
    except Exception:
        return _part("not_confirmed", source="dart", error_class=error_class), attempts


def _coverage_is_complete(
    partitions: list[Any], market: str, start: date, end: date, today: date
):
    expected = {
        (source, category, target_date)
        for target_date in (
            start + timedelta(days=n) for n in range((end - start).days + 1)
        )
        for source, category, source_market in expected_sources_for_date(target_date)
        if source_market == market
        and category in _CALENDAR_COVERAGE_CATEGORIES
        and not (source == "dart" and target_date >= today)
    }
    observed = {
        (part.source, part.category, part.partitionDate): part
        for part in partitions
        if part.market == market and part.category in _CALENDAR_COVERAGE_CATEGORIES
    }
    if not expected:
        return False, None, "CoverageUnavailable"
    relevant = [observed.get(key) for key in expected]
    if any(part is None or part.status != "succeeded" for part in relevant):
        last_times = [
            part.finishedAt
            for part in relevant
            if part is not None and part.finishedAt is not None
        ]
        return False, _latest_time(last_times), "CoverageIncomplete"
    return True, _latest_time([part.finishedAt for part in relevant]), None


async def _calendar(
    symbol: str, market: str, now: datetime
) -> tuple[LatestContextPart, int]:
    start = (now - timedelta(days=30)).date()
    end = (now + timedelta(days=30)).date()
    try:
        async with AsyncSessionLocal() as db:
            result = await MarketEventsQueryService(db).list_for_range(
                start, end, market=market, symbol=symbol
            )
        event_rows = [
            item for item in result.events if item.category in _CALENDAR_CATEGORIES
        ]
        events = [item.model_dump(mode="json") for item in event_rows]
        event_time = _latest_time(
            [item.first_received_at or item.updated_at for item in event_rows]
        )
    except Exception as exc:
        return _part(
            "not_confirmed", source="market_events", error_class=type(exc).__name__
        ), 0
    try:
        async with AsyncSessionLocal() as db:
            coverage = await MarketEventsFreshnessService(db).get_coverage_matrix(
                start, end, now=now, include_opt_in=True
            )
        complete, coverage_time, coverage_error = _coverage_is_complete(
            coverage.partitions, market, start, end, now.astimezone(KST).date()
        )
        basis_time = event_time or coverage_time
        if events and not complete:
            return _part(
                "stale",
                source="market_events",
                basis_time=basis_time,
                items=events,
                error_class=coverage_error,
            ), 0
        if not complete:
            return _part(
                "not_confirmed",
                source="market_events",
                basis_time=basis_time,
                error_class=coverage_error,
            ), 0
        return (
            _part(
                "ok" if events else "confirmed_none",
                source="market_events",
                basis_time=basis_time,
                items=events,
            ),
            0,
        )
    except Exception as exc:
        return (
            _part(
                "stale" if events else "not_confirmed",
                source="market_events",
                basis_time=event_time,
                items=events,
                error_class=type(exc).__name__,
            ),
            0,
        )


def _has_rows(value: Any) -> bool:
    if isinstance(value, list):
        return bool(value)
    if isinstance(value, dict):
        return any(_has_rows(item) for item in value.values())
    return False


def _flow_error(symbol_signals: dict[str, Any]) -> str | None:
    return next(
        (
            str(block.get("error_class"))
            for group in ("reference", "risk")
            for source, block in symbol_signals.get(group, {}).items()
            if source not in {"toss_investor_rankings", "trading_flags"}
            if block.get("status") == "error" and block.get("error_class")
        ),
        None,
    )


async def _investor_flows(symbol: str, market: str) -> tuple[LatestContextPart, int]:
    sources: set[str] = {"kr_market_daily"}
    if market != "kr":
        return _part("unsupported", source="kr_market_daily"), 0
    observed_date = today_kst()
    try:
        async with AsyncSessionLocal() as db:
            daily = await read_latest_investor_context(db, observed_date)
    except Exception as exc:
        return (
            _part(
                "not_confirmed",
                source="kr_market_daily",
                error_class=type(exc).__name__,
            ),
            0,
        )

    items: list[dict[str, Any]] = []
    groups = daily.get("investor_groups", {}).get("value", {})
    for market_group, rows in groups.items():
        for row in rows or []:
            items.append(
                {
                    "kind": "daily_investor_group",
                    "scope": "market",
                    "source": "kr_market_daily",
                    "market_group": market_group,
                    "basis_time": row.get("first_received_at"),
                    "trade_date": row.get("trade_date"),
                    "basis": row.get("basis"),
                    "unit": {
                        "amount": row.get("amount_unit"),
                        "quantity": row.get("quantity_unit"),
                    },
                    "provisional": row.get("basis") != "confirmed",
                    **row,
                }
            )
    intraday = daily.get("investor_intraday", {}).get("value", {})
    for series, snapshot in intraday.items():
        if snapshot is None:
            continue
        for row in snapshot.get("groups", []):
            items.append(
                {
                    "kind": "latest_intraday_snapshot",
                    "scope": "market",
                    "source": "kr_market_daily",
                    "market_group": series,
                    "basis_time": snapshot.get("provider_at"),
                    "trade_date": snapshot.get("trade_date"),
                    "unit": {
                        "amount": row.get("amount_unit"),
                        "quantity": row.get("quantity_unit"),
                    },
                    "provisional": True,
                    **row,
                }
            )

    symbol_signals: dict[str, Any] = {"reference": {}, "risk": {}}
    symbol_error = None
    try:
        symbol_signals = await handle_get_kr_flow_signals(symbol, days=1)
    except Exception as exc:
        symbol_error = type(exc).__name__
    source_blocks = [
        ("reference", source, value)
        for source, value in symbol_signals.get("reference", {}).items()
    ] + [
        ("risk", source, value)
        for source, value in symbol_signals.get("risk", {}).items()
        if source != "trading_flags"
    ]
    provider_calls = sum(
        int(block.get("provider_attempts") or 0) for _, _, block in source_blocks
    )
    for group, source, block in source_blocks:
        if not _has_rows(block.get("data")):
            continue
        scope = "market" if source == "toss_investor_rankings" else "symbol"
        sources.add(source)
        items.append(
            {
                "kind": "symbol_flow_source",
                "scope": scope,
                "source_group": group,
                "source": source,
                "basis_time": block.get("as_of"),
                "unit": block.get("unit", "provider_defined"),
                "provisional": True,
                "data": block["data"],
            }
        )

    error_class = symbol_error or _flow_error(symbol_signals)
    has_stored = any(item.get("source") == "kr_market_daily" for item in items)
    if error_class and has_stored:
        status = "stale"
    elif any(item.get("scope") == "symbol" for item in items):
        status = "ok"
    elif error_class:
        status = "not_confirmed"
    elif (
        error_class
        or daily.get("investor_groups", {}).get("reason")
        or daily.get("investor_intraday", {}).get("reason")
    ):
        status = "not_confirmed"
        error_class = error_class or "StoredDataUnavailable"
    else:
        status = "confirmed_none"
    basis_time = _latest_time([item.get("basis_time") for item in items])
    return _part(
        status,
        source=sorted(sources),
        basis_time=basis_time,
        items=items,
        error_class=error_class,
    ), provider_calls


@router.get("/api/research-minutes/latest-context")
async def get_latest_research_context(
    market: Literal["kr", "us"],
    symbol: Annotated[str, Query(min_length=1, max_length=16)],
) -> LatestResearchContext:
    # Authentication is enforced by the existing research-minutes machine-token middleware.
    normalized = symbol.strip().upper()
    if not normalized:
        raise HTTPException(status_code=422, detail="symbol must not be blank")
    if market == "kr" and normalized.isdigit():
        normalized = normalized.zfill(6)
    observed = datetime.now(UTC)
    news, news_calls = await _news(normalized, market)
    disclosures, disclosure_calls = await _disclosures(normalized, market)
    calendar, calendar_calls = await _calendar(normalized, market, observed)
    flows, flow_calls = await _investor_flows(normalized, market)
    (
        (fundamentals, fundamentals_calls),
        (short_credit, short_credit_calls),
    ) = await read_symbol_extras(normalized, market, observed)
    return LatestResearchContext(
        market=market,
        symbol=normalized,
        read_at=datetime.now(UTC),
        news=news,
        disclosures=disclosures,
        calendar_events=calendar,
        investor_flows=flows,
        fundamentals=fundamentals,
        short_credit=short_credit,
        provider_calls=(
            news_calls
            + disclosure_calls
            + calendar_calls
            + flow_calls
            + fundamentals_calls
            + short_credit_calls
        ),
    )
