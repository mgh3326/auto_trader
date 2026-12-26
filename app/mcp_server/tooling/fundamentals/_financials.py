"""Handlers for get_financials, get_insider_transactions, get_earnings_calendar tools."""

from __future__ import annotations

import datetime
import logging
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import AsyncSessionLocal
from app.core.symbol import looks_like_kr_equity_code, to_db_symbol
from app.core.timezone import today_kst, today_us
from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.tooling.fundamentals._helpers import (
    normalize_equity_market,
    normalize_market_with_crypto,
)
from app.mcp_server.tooling.fundamentals_sources_finnhub import (
    _fetch_earnings_calendar_finnhub,
    _fetch_financials_finnhub,
    _fetch_insider_transactions_finnhub,
)
from app.mcp_server.tooling.fundamentals_sources_naver import (
    _fetch_financials_naver,
)
from app.mcp_server.tooling.fundamentals_sources_yfinance import (
    _fetch_financials_yfinance,
)
from app.mcp_server.tooling.shared import (
    error_payload as _error_payload,
)
from app.mcp_server.tooling.shared import (
    is_crypto_market as _is_crypto_market,
)
from app.mcp_server.tooling.shared import (
    is_korean_equity_code as _is_korean_equity_code,
)
from app.models.market_events import MarketEventIngestionPartition
from app.services.benzinga_http import calendars_enabled as benzinga_calendars_enabled
from app.services.market_events.freshness_service import _ensure_aware, _is_stale
from app.services.market_events.query_service import (
    MarketEventsQueryService,
    select_current_metric_value,
)

logger = logging.getLogger(__name__)

# ROB-1384 — closed failure vocabulary for the earnings lookup path. Sessions
# must be able to distinguish "lookup failed" from "no earnings scheduled".
EARNINGS_LOOKUP_FAILED = "earnings_lookup_failed"


def _has_financial_values(payload: dict[str, Any]) -> bool:
    """Return true only when a provider supplied at least one real metric value."""

    def _has_value(value: Any) -> bool:
        if isinstance(value, dict):
            return any(_has_value(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(_has_value(item) for item in value)
        return value is not None

    metrics = payload.get("metrics")
    if isinstance(metrics, dict) and _has_value(metrics):
        return True

    reports = payload.get("reports")
    if isinstance(reports, (list, tuple)):
        return any(
            isinstance(report, dict) and _has_value(report.get("data"))
            for report in reports
        )

    data = payload.get("data")
    return isinstance(data, dict) and _has_value(data)


def _financial_period_count(payload: dict[str, Any]) -> int:
    for key in ("periods", "reports", "data"):
        value = payload.get(key)
        if isinstance(value, (dict, list, tuple)):
            return len(value)
    return 0


def _annotate_financial_availability(payload: dict[str, Any]) -> dict[str, Any]:
    result = dict(payload)
    if _has_financial_values(result):
        result["status"] = "available"
        result["scoreable"] = True
        result.pop("reason", None)
        result.pop("evidence", None)
        return result

    result["status"] = "unavailable"
    result["scoreable"] = False
    result["reason"] = "financial_metrics_unavailable"
    result["evidence"] = {
        "source": result.get("source"),
        "statement": result.get("statement"),
        "freq": result.get("freq"),
        "period_count": _financial_period_count(result),
    }
    return result


async def handle_get_financials(
    symbol: str,
    statement: str = "income",
    freq: str = "annual",
    market: str | None = None,
) -> dict[str, Any]:
    symbol = (symbol or "").strip()
    if not symbol:
        raise CallerInputError("symbol is required")

    statement = (statement or "income").strip().lower()
    if statement not in ("income", "balance", "cashflow"):
        raise CallerInputError("statement must be 'income', 'balance', or 'cashflow'")

    freq = (freq or "annual").strip().lower()
    if freq not in ("annual", "quarterly"):
        raise CallerInputError("freq must be 'annual' or 'quarterly'")

    if _is_crypto_market(symbol):
        raise CallerInputError(
            "Financial statements are not available for cryptocurrencies"
        )

    if market is None:
        if _is_korean_equity_code(symbol):
            market = "kr"
        else:
            market = "us"

    normalized_market = normalize_equity_market(market)

    try:
        if normalized_market == "kr":
            payload = await _fetch_financials_naver(symbol, statement, freq)
            return _annotate_financial_availability(payload)
        try:
            payload = await _fetch_financials_finnhub(symbol, statement, freq)
        except (ValueError, Exception):
            payload = await _fetch_financials_yfinance(symbol, statement, freq)
        if payload.get("data_state") == "missing":
            return payload
        return _annotate_financial_availability(payload)
    except Exception as exc:
        source = "naver" if normalized_market == "kr" else "yfinance"
        instrument_type = "equity_kr" if normalized_market == "kr" else "equity_us"
        return _error_payload(
            source=source,
            message=str(exc),
            symbol=symbol,
            instrument_type=instrument_type,
        )


async def handle_get_insider_transactions(
    symbol: str,
    limit: int = 20,
) -> dict[str, Any]:
    symbol = (symbol or "").strip()
    if not symbol:
        raise CallerInputError("symbol is required")

    capped_limit = min(max(limit, 1), 100)

    if _is_crypto_market(symbol):
        raise CallerInputError("Insider transactions are only available for US stocks")
    if _is_korean_equity_code(symbol):
        raise CallerInputError("Insider transactions are only available for US stocks")

    try:
        return await _fetch_insider_transactions_finnhub(symbol, capped_limit)
    except Exception as exc:
        return _error_payload(
            source="finnhub",
            message=str(exc),
            symbol=symbol,
            instrument_type="equity_us",
        )


def _parse_iso_date(value: str | None, *, field_name: str) -> datetime.date | None:
    if value is None:
        return None
    try:
        return datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise CallerInputError(
            f"{field_name} must be ISO format (e.g., '2024-01-15')"
        ) from exc


def _normalize_kr_calendar_symbol(symbol: str | None) -> str | None:
    if symbol is None:
        return None
    normalized = symbol.strip().upper()
    if normalized.startswith("A") and looks_like_kr_equity_code(normalized[1:]):
        normalized = normalized[1:]
    if normalized.isdigit() and len(normalized) < 6:
        normalized = normalized.zfill(6)
    return normalized


def _is_kr_earnings_calendar_symbol(symbol: str) -> bool:
    normalized = symbol.strip().upper()
    return looks_like_kr_equity_code(normalized) or (
        normalized.startswith("A") and looks_like_kr_equity_code(normalized[1:])
    )


def _normalize_calendar_date_window(
    from_date: str | None,
    to_date: str | None,
    *,
    today: datetime.date,
) -> tuple[datetime.date, datetime.date]:
    start = _parse_iso_date(from_date, field_name="from_date") or today
    end = _parse_iso_date(to_date, field_name="to_date") or (
        start + datetime.timedelta(days=30)
    )
    if start > end:
        raise CallerInputError("from_date must be <= to_date")
    return start, end


def _resolve_earnings_calendar_market(
    symbol: str | None,
    market: str | None,
) -> str:
    if symbol and _is_crypto_market(symbol):
        raise CallerInputError(
            "Earnings calendar is not available for cryptocurrencies"
        )
    if market is not None:
        normalized = normalize_market_with_crypto(market)
        if normalized == "crypto":
            raise CallerInputError(
                "Earnings calendar is not available for cryptocurrencies"
            )
        return normalized
    if symbol and _is_kr_earnings_calendar_symbol(symbol):
        return "kr"
    return "us"


def _number_or_none(value: Decimal | int | float | None) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        as_float = float(value)
        return int(as_float) if as_float.is_integer() else as_float
    return value


def _metric_value(event: Any, metric_name: str, field_name: str) -> int | float | None:
    value = select_current_metric_value(event, metric_name)
    return _number_or_none(getattr(value, field_name)) if value is not None else None


async def _fetch_earnings_calendar_market_events_kr(
    symbol: str | None,
    from_date: str | None,
    to_date: str | None,
) -> dict[str, Any]:
    normalized_symbol = _normalize_kr_calendar_symbol(symbol)
    if normalized_symbol and not looks_like_kr_equity_code(normalized_symbol):
        raise CallerInputError("KR earnings calendar requires a Korean equity code")

    start, end = _normalize_calendar_date_window(from_date, to_date, today=today_kst())

    async with AsyncSessionLocal() as db:
        svc = MarketEventsQueryService(db)
        response = await svc.list_for_range(
            start,
            end,
            category="earnings",
            market="kr",
            symbol=normalized_symbol,
        )

    earnings: list[dict[str, Any]] = []
    for event in response.events:
        earnings.append(
            {
                "symbol": event.symbol,
                "company_name": event.company_name,
                "date": event.event_date.isoformat(),
                "hour": event.time_hint or "unknown",
                "time_hint": event.time_hint or "unknown",
                "eps_estimate": _metric_value(event, "eps", "forecast"),
                "eps_actual": _metric_value(event, "eps", "actual"),
                "revenue_estimate": _metric_value(event, "revenue", "forecast"),
                "revenue_actual": _metric_value(event, "revenue", "actual"),
                "quarter": event.fiscal_quarter,
                "year": event.fiscal_year,
                "status": event.status,
                "source": event.source,
                "source_event_id": event.source_event_id,
                "source_url": event.source_url,
                "title": event.title,
            }
        )

    return {
        "symbol": normalized_symbol,
        "instrument_type": "equity_kr",
        "market": "kr",
        "source": "market_events",
        "sources": sorted({item["source"] for item in earnings}),
        "from_date": start.isoformat(),
        "to_date": end.isoformat(),
        "count": len(earnings),
        "earnings": earnings,
        "warning": (
            "KR earnings calendar is backed by market_events rows only "
            "(WiseFn scheduled earnings and DART filings classified as earnings). "
            "Shareholder meetings, ex-dividend dates, IR, and conferences are not "
            "covered by this tool yet."
        ),
    }


async def _us_earnings_ingestion_freshness(
    db: AsyncSession,
    start: datetime.date,
    end: datetime.date,
) -> tuple[str | None, bool]:
    """Newest succeeded US earnings ingestion → (data_as_of ISO|None, stale).

    Restricted to partitions whose ``partition_date`` falls inside the
    requested window — a partition is keyed by the event date it ingests, so
    an out-of-window success proves nothing about these rows (ROB-1384 S1).
    Mirrors ``earnings_context._kr_ingestion_freshness`` — reuses the
    market_events STALE_AFTER_HOURS threshold. No succeeded partition in the
    window is reported as stale.
    """
    stmt = select(func.max(MarketEventIngestionPartition.finished_at)).where(
        MarketEventIngestionPartition.market == "us",
        MarketEventIngestionPartition.category == "earnings",
        MarketEventIngestionPartition.status == "succeeded",
        MarketEventIngestionPartition.partition_date >= start,
        MarketEventIngestionPartition.partition_date <= end,
    )
    finished_at = (await db.execute(stmt)).scalar_one_or_none()
    if finished_at is None:
        return (None, True)
    aware = _ensure_aware(finished_at)
    return (
        aware.date().isoformat(),
        _is_stale(aware, now=datetime.datetime.now(datetime.UTC)),
    )


async def _fetch_earnings_calendar_market_events_us(
    symbol: str | None,
    start: datetime.date,
    end: datetime.date,
) -> dict[str, Any] | None:
    """Read stored US earnings rows as the degraded fallback for a failed
    live Finnhub fetch (ROB-1384).

    Never raises — returns ``None`` when the store read itself fails, so the
    caller can still emit the closed error payload.
    """
    normalized_symbol = to_db_symbol(symbol.strip()).upper() if symbol else None
    try:
        async with AsyncSessionLocal() as db:
            svc = MarketEventsQueryService(db)
            response = await svc.list_for_range(
                start,
                end,
                category="earnings",
                market="us",
                symbol=normalized_symbol,
            )
            data_as_of, stale = await _us_earnings_ingestion_freshness(db, start, end)
    except Exception:
        logger.warning("us earnings market_events fallback read failed", exc_info=True)
        return None

    earnings: list[dict[str, Any]] = []
    for event in response.events:
        earnings.append(
            {
                "symbol": event.symbol,
                "company_name": event.company_name,
                "date": event.event_date.isoformat(),
                "hour": event.time_hint or "unknown",
                "time_hint": event.time_hint or "unknown",
                "eps_estimate": _metric_value(event, "eps", "forecast"),
                "eps_actual": _metric_value(event, "eps", "actual"),
                "revenue_estimate": _metric_value(event, "revenue", "forecast"),
                "revenue_actual": _metric_value(event, "revenue", "actual"),
                "quarter": event.fiscal_quarter,
                "year": event.fiscal_year,
                "status": event.status,
                "source": event.source,
                "source_event_id": event.source_event_id,
                "source_url": event.source_url,
                "title": event.title,
            }
        )

    return {
        "symbol": normalized_symbol,
        "instrument_type": "equity_us",
        "market": "us",
        # The stored rows were ingested from Finnhub; "finnhub" names the data
        # provider. served_by/fallback_source name the store that answered.
        "source": "finnhub",
        "served_by": "market_events",
        "sources": sorted({item["source"] for item in earnings}),
        "from_date": start.isoformat(),
        "to_date": end.isoformat(),
        "count": len(earnings),
        "earnings": earnings,
        "data_state": "stale" if stale else "degraded",
        "stale": stale,
        "data_as_of": data_as_of,
    }


# hk 6513 r6 — ``hour`` is the provider code vocabulary the earnings context
# consumer maps (``bmo``/``amc``/``dmh``); our own closed ``time_hint`` stays in
# ``time_hint``. A row whose ``hour`` held ``after_close`` skipped the consumer's
# mapping and reported its release timing as unknown.
_TIME_HINT_TO_HOUR = {
    "before_open": "bmo",
    "after_close": "amc",
    "during_market": "dmh",
    "unknown": "unknown",
}


async def _merge_benzinga_earnings(
    payload: dict[str, Any],
    start: datetime.date,
    end: datetime.date,
    symbol: str | None,
) -> dict[str, Any]:
    """Union stored Benzinga earnings rows into a successful Finnhub payload.

    Applies only when the Benzinga calendar gate is exactly ``"true"`` and the
    window holds at least one stored ``source="benzinga"`` earnings row that
    Finnhub does not already cover for the same (symbol, date). Every other
    case returns the Finnhub payload unchanged, so a gate-off or empty store
    reads byte-identically to before this union existed.

    Union rule (explicit, also in the contract text): Finnhub stays
    authoritative for any (symbol, date) it reports — a Benzinga row is never
    added on top of a Finnhub one — and Benzinga only adds rows Finnhub does
    not cover, each labelled ``source="benzinga"``. Fail-soft: a store read
    failure leaves the Finnhub answer untouched.
    """
    if not benzinga_calendars_enabled():
        return payload

    normalized_symbol = to_db_symbol(symbol.strip()).upper() if symbol else None
    try:
        async with AsyncSessionLocal() as db:
            svc = MarketEventsQueryService(db)
            response = await svc.list_for_range(
                start,
                end,
                category="earnings",
                market="us",
                source="benzinga",
                symbol=normalized_symbol,
            )
    except Exception:
        logger.warning(
            "benzinga earnings union read failed; serving Finnhub rows only",
            exc_info=True,
        )
        return payload

    if not response.events:
        return payload

    rows = list(payload.get("earnings") or [])
    covered: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("symbol") or not row.get("date"):
            continue
        covered.add(
            (to_db_symbol(str(row["symbol"]).strip()).upper(), str(row["date"]))
        )
    added = 0
    for event in response.events:
        key = (event.symbol, event.event_date.isoformat())
        if key in covered:
            continue
        rows.append(
            {
                "symbol": event.symbol,
                "company_name": event.company_name,
                "date": event.event_date.isoformat(),
                "hour": _TIME_HINT_TO_HOUR.get(event.time_hint or "unknown", "unknown"),
                "time_hint": event.time_hint or "unknown",
                "eps_estimate": _metric_value(event, "eps", "forecast"),
                "eps_actual": _metric_value(event, "eps", "actual"),
                "revenue_estimate": _metric_value(event, "revenue", "forecast"),
                "revenue_actual": _metric_value(event, "revenue", "actual"),
                "quarter": event.fiscal_quarter,
                "year": event.fiscal_year,
                "status": event.status,
                "source": event.source,
                "source_event_id": event.source_event_id,
                "source_url": event.source_url,
                "title": event.title,
            }
        )
        covered.add(key)
        added += 1

    if not added:
        return payload

    out = dict(payload)
    out["earnings"] = rows
    out["count"] = len(rows)
    out["sources"] = sorted(
        {"finnhub", "benzinga"}
        | {row.get("source") for row in rows if row.get("source")}
    )
    out["benzinga_union"] = {
        "added_rows": added,
        "rule": "finnhub_wins_on_co_observed_symbol_date",
    }
    return out


def _mark_us_earnings_fallback(
    fallback: dict[str, Any],
    exc: Exception,
) -> dict[str, Any]:
    """Overlay explicit degradation/provenance on the stored-row payload."""
    out = dict(fallback)
    out["degraded"] = True
    out["fetch_error"] = type(exc).__name__
    out["fallback_source"] = "market_events"
    out["provider_provenance"] = [
        {
            "provider": "finnhub",
            "served_by": "market_events",
            "mode": "fallback",
            "status": "error",
            "error_code": type(exc).__name__,
        }
    ]
    out["warning"] = (
        "Live Finnhub earnings fetch failed; serving stored market_events "
        "rows that may be stale. Absence of an event here is not proof that "
        "no earnings are scheduled."
    )
    return out


async def handle_get_earnings_calendar(
    symbol: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    market: str | None = None,
) -> dict[str, Any]:
    symbol = (symbol or "").strip() if symbol else None
    normalized_market = _resolve_earnings_calendar_market(symbol, market)

    if normalized_market == "kr":
        return await _fetch_earnings_calendar_market_events_kr(
            symbol,
            from_date,
            to_date,
        )

    if symbol and _is_kr_earnings_calendar_symbol(symbol):
        raise CallerInputError("Use market='kr' for Korean equities")

    start, end = _normalize_calendar_date_window(from_date, to_date, today=today_us())

    try:
        payload = await _fetch_earnings_calendar_finnhub(
            symbol,
            start.isoformat(),
            end.isoformat(),
        )
    except Exception as exc:
        # ROB-1384 — never let a lookup failure masquerade as "no earnings".
        # Serve stored market_events rows as an explicitly degraded fallback
        # when they exist; otherwise return a closed-reason error payload.
        # The seam stays fail-soft: a fallback read error must never escape.
        try:
            fallback = await _fetch_earnings_calendar_market_events_us(
                symbol, start, end
            )
        except Exception:
            logger.warning("us earnings fallback loader raised", exc_info=True)
            fallback = None
        if fallback is not None and fallback["count"]:
            return _mark_us_earnings_fallback(fallback, exc)
        payload = _error_payload(
            source="finnhub",
            # asyncio.wait_for timeouts produce TimeoutError with an empty
            # str() — an empty message would be falsy downstream, so fall
            # back to the exception class name (ROB-1384 B1).
            message=str(exc) or type(exc).__name__,
            symbol=symbol,
            instrument_type="equity_us",
            suggestion=(
                "earnings lookup failed — retry get_earnings_calendar; a "
                "failed lookup is not evidence that no earnings are scheduled"
            ),
        )
        payload["market"] = "us"
        payload["error_code"] = EARNINGS_LOOKUP_FAILED
        payload["error_class"] = type(exc).__name__
        payload["data_state"] = "missing"
        payload["fallback_source"] = "market_events"
        payload["fallback_status"] = "unavailable" if fallback is None else "empty"
        return payload
    return await _merge_benzinga_earnings(payload, start, end, symbol)
