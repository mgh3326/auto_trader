"""On-demand context reads for a single equity symbol."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Query

from app.core.db import AsyncSessionLocal
from app.core.timezone import today_kst
from app.mcp_server.tooling.analysis_tool_handlers import get_disclosures_impl
from app.mcp_server.tooling.fundamentals._news import handle_get_news
from app.mcp_server.tooling.kr_flow_signals import handle_get_kr_flow_signals
from app.schemas.research_latest_context import (
    LatestContextPart,
    LatestResearchContext,
)
from app.services.kr_market_daily import read_market_daily_context
from app.services.market_events.session_calendar import previous_trading_session
from app.services.market_events.query_service import MarketEventsQueryService

router = APIRouter(prefix="/trading", tags=["research-minutes-latest"])
_CALENDAR_CATEGORIES = {
    "earnings",
    "dividend",
    "corporate_event",
    "split",
    "merger_acquisition",
}


def _part(status: str, items: list[dict] | None = None) -> LatestContextPart:
    return LatestContextPart(status=status, items=items or [])


async def _news(symbol: str, market: str) -> tuple[LatestContextPart, int]:
    try:
        result = await handle_get_news(symbol, market=market, limit=10)
        if result.get("symbol_state") == "fetch_failed":
            return LatestContextPart(
                status="not_confirmed",
                error_class=result.get("error_class") or "ProviderError",
            ), 1
        items = result.get("news") or []
        return _part("ok" if items else "confirmed_none", items), 1
    except Exception as exc:  # provider/service boundary; expose class only
        return LatestContextPart(
            status="not_confirmed", error_class=type(exc).__name__
        ), 1


async def _disclosures(symbol: str, market: str) -> tuple[LatestContextPart, int]:
    if market != "kr":
        return _part("unsupported"), 0
    try:
        result = await get_disclosures_impl(symbol, days=30, limit=20)
        if not result.get("success"):
            return LatestContextPart(
                status="not_confirmed",
                error_class="ProviderError" if result.get("error") else "Unavailable",
            ), 1
        items = result.get("filings") or []
        return _part("ok" if items else "confirmed_none", items), 1
    except Exception as exc:
        return LatestContextPart(
            status="not_confirmed", error_class=type(exc).__name__
        ), 1


async def _calendar(
    symbol: str, market: str, now: datetime
) -> tuple[LatestContextPart, int]:
    try:
        async with AsyncSessionLocal() as db:
            result = await MarketEventsQueryService(db).list_for_range(
                (now - timedelta(days=30)).date(),
                (now + timedelta(days=30)).date(),
                market=market,
                symbol=symbol,
            )
        events = [
            item.model_dump(mode="json")
            for item in result.events
            if item.category in _CALENDAR_CATEGORIES
        ]
        return _part("ok" if events else "confirmed_none", events), 0
    except Exception as exc:
        return LatestContextPart(
            status="not_confirmed", error_class=type(exc).__name__
        ), 0


async def _investor_flows(symbol: str, market: str) -> tuple[LatestContextPart, int]:
    if market != "kr":
        return _part("unsupported"), 0
    try:
        observed_date = today_kst()
        daily_date = previous_trading_session("kr", observed_date)
        if daily_date is None:
            return LatestContextPart(
                status="not_confirmed", error_class="CalendarUnavailable"
            ), 0
        async with AsyncSessionLocal() as db:
            daily = await read_market_daily_context(db, daily_date)
            intraday_context = (
                daily
                if daily_date == observed_date
                else await read_market_daily_context(db, observed_date)
            )
        symbol_signals = await handle_get_kr_flow_signals(symbol, days=1)
    except Exception as exc:
        return LatestContextPart(
            status="not_confirmed", error_class=type(exc).__name__
        ), 0

    items: list[dict] = []
    groups = daily.get("investor_groups", {}).get("value", {})
    for market_group, rows in groups.items():
        for row in rows or []:
            items.append(
                {
                    "kind": "daily_investor_group",
                    "market_group": market_group,
                    "basis_time": row.get("first_received_at"),
                    "trade_date": daily_date.isoformat(),
                    "basis": row.get("basis"),
                    "unit": {
                        "amount": row.get("amount_unit"),
                        "quantity": row.get("quantity_unit"),
                    },
                    "provisional": row.get("basis") != "confirmed",
                    **row,
                }
            )
    intraday = intraday_context.get("investor_intraday", {}).get("value", {})
    for series, snapshot in intraday.items():
        if snapshot is None:
            continue
        for row in snapshot.get("groups", []):
            items.append(
                {
                    "kind": "latest_intraday_snapshot",
                    "market_group": series,
                    "basis_time": snapshot.get("provider_at"),
                    "unit": {
                        "amount": row.get("amount_unit"),
                        "quantity": row.get("quantity_unit"),
                    },
                    "provisional": True,
                    **row,
                }
            )

    source_blocks = [
        ("reference", source, value)
        for source, value in symbol_signals.get("reference", {}).items()
    ] + [
        ("risk", source, value)
        for source, value in symbol_signals.get("risk", {}).items()
        if source != "trading_flags"
    ]
    provider_calls = len(source_blocks)
    for group, source, block in source_blocks:
        if block.get("status") in {"ok", "empty"} and block.get("data"):
            items.append(
                {
                    "kind": "symbol_flow_source",
                    "source_group": group,
                    "source": source,
                    "basis_time": block.get("as_of"),
                    "unit": block.get("unit", "provider_defined"),
                    "provisional": True,
                    "data": block["data"],
                }
            )
    if not items and any(
        block.get("status") == "error" for _, _, block in source_blocks
    ):
        error_class = next(
            (
                block.get("error_class")
                for _, _, block in source_blocks
                if block.get("error_class")
            ),
            "ProviderError",
        )
        return LatestContextPart(
            status="not_confirmed", error_class=error_class
        ), provider_calls
    return _part("ok" if items else "confirmed_none", items), provider_calls


@router.get("/api/research-minutes/latest-context")
async def get_latest_research_context(
    market: Literal["kr", "us"],
    symbol: Annotated[str, Query(min_length=1, max_length=16)],
) -> LatestResearchContext:
    # The existing research-minutes middleware authenticates this route prefix
    # before dispatch; session cookies do not satisfy that machine-token gate.
    normalized = symbol.strip().upper()
    if market == "kr" and normalized.isdigit():
        normalized = normalized.zfill(6)
    observed = datetime.now(UTC)
    news, news_calls = await _news(normalized, market)
    disclosures, disclosure_calls = await _disclosures(normalized, market)
    calendar, calendar_calls = await _calendar(normalized, market, observed)
    flows, flow_calls = await _investor_flows(normalized, market)
    return LatestResearchContext(
        market=market,
        symbol=normalized,
        read_at=datetime.now(UTC),
        news=news,
        disclosures=disclosures,
        calendar_events=calendar,
        investor_flows=flows,
        provider_calls=news_calls + disclosure_calls + calendar_calls + flow_calls,
    )
