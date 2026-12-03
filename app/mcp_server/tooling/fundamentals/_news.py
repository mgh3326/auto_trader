# app/mcp_server/tooling/fundamentals/_news.py
"""Handler for get_news tool (routes through symbol_news_service, ROB-423)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from app.core.symbol import to_db_symbol
from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.tooling.fundamentals._helpers import normalize_market_with_crypto
from app.mcp_server.tooling.shared import (
    error_payload as _error_payload,
)
from app.mcp_server.tooling.shared import (
    is_crypto_market as _is_crypto_market,
)
from app.mcp_server.tooling.shared import (
    is_korean_equity_code as _is_korean_equity_code,
)
from app.mcp_server.tooling.shared import (
    normalize_symbol_input as _normalize_symbol_input,
)
from app.mcp_server.tooling.symbol_state import (
    SYMBOL_STATE_FETCH_FAILED,
    SYMBOL_STATE_NO_ITEMS,
    SYMBOL_STATE_OK,
    SYMBOL_STATE_STALE_COPY,
)
from app.services import symbol_news_service
from app.services.news_event_key import EventCandidate, assign_event_keys
from app.services.publication_time import is_valid_offset, render_publication

_INSTRUMENT_BY_MARKET = {"kr": "equity_kr", "us": "equity_us", "crypto": "crypto"}
# Align the on-demand symbol-news envelope with the existing news-readiness
# policy (180 minutes). The timestamp remains visible even after expiry.
# Canonical definition lives on the service (#904) — keep the alias for
# existing importers.
NEWS_FRESHNESS_MAX_AGE_SECONDS = symbol_news_service.NEWS_FRESHNESS_MAX_AGE_SECONDS


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _news_freshness_fields(
    result: symbol_news_service.SymbolNewsFetchResult,
    *,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    observed = _aware_utc(observed_at) or datetime.now(tz=UTC)
    fetched_at = _aware_utc(result.fetched_at)
    if fetched_at is None:
        fetched_values = [
            value
            for article in result.articles
            if (value := _aware_utc(article.fetched_at)) is not None
        ]
        fetched_at = min(fetched_values) if fetched_values else None

    data_age_seconds = (
        max(0.0, (observed - fetched_at).total_seconds())
        if fetched_at is not None
        else None
    )
    cache_hit = result.cache_hit or bool(result.degraded and result.articles)
    fallback_source = result.fallback_source
    if fallback_source is None and result.degraded and result.articles:
        fallback_source = "news_articles"

    provenance = result.provider_provenance
    if not provenance:
        if result.status in {"error", "unavailable"}:
            served_by = None
            mode = "none"
        elif fallback_source is not None:
            served_by = fallback_source
            mode = "fallback" if result.degraded else "cache"
        else:
            served_by = result.provider
            mode = "live"
        provenance = [
            {
                "provider": result.provider,
                "served_by": served_by,
                "mode": mode,
                "status": "error" if result.degraded else result.status,
                "error_code": result.fetch_error or result.error_code,
            }
        ]

    if result.status in {"error", "unavailable"}:
        data_state = "missing"
    elif data_age_seconds is not None and (
        data_age_seconds > NEWS_FRESHNESS_MAX_AGE_SECONDS
    ):
        data_state = "stale"
    elif (
        fetched_at is None
        or result.degraded
        or any(item.get("status") == "error" for item in provenance)
    ):
        data_state = "degraded"
    else:
        data_state = "fresh"

    fetched_at_iso = fetched_at.isoformat() if fetched_at is not None else None
    return {
        "data_state": data_state,
        # Explicit staleness flag (#904): a cached fallback past the freshness
        # window must be unmissable even if a consumer never reads data_state.
        "stale": data_state == "stale",
        "derived_as_of": fetched_at_iso,
        "fetched_at": fetched_at_iso,
        "data_age_seconds": data_age_seconds,
        "cache_hit": cache_hit,
        "fallback_source": fallback_source,
        "provider_provenance": provenance,
    }


def _news_symbol_state(
    result: symbol_news_service.SymbolNewsFetchResult,
    *,
    observed_at: datetime | None = None,
) -> str:
    if result.status in {"error", "unavailable"}:
        return SYMBOL_STATE_FETCH_FAILED
    failed = result.degraded or result.provider_unreadable
    if not result.articles:
        return SYMBOL_STATE_FETCH_FAILED if failed else SYMBOL_STATE_NO_ITEMS
    if failed:
        return SYMBOL_STATE_STALE_COPY
    # The newest acquisition: older stored rows filling the page do not turn a
    # successful live lookup into a stale copy.
    acquired = [
        value
        for article in result.articles
        if (value := _aware_utc(article.fetched_at)) is not None
    ]
    newest = max(acquired) if acquired else _aware_utc(result.fetched_at)
    if symbol_news_service.news_fetch_is_stale(newest, now=observed_at):
        return SYMBOL_STATE_STALE_COPY
    return SYMBOL_STATE_OK


def _news_items(
    result: symbol_news_service.SymbolNewsFetchResult,
    *,
    symbol: str,
    market: str,
) -> list[dict[str, Any]]:
    key_symbol = to_db_symbol(symbol) if market == "us" else symbol
    event_keys = assign_event_keys(
        market,
        key_symbol,
        [
            EventCandidate(
                title=article.title,
                url=article.canonical_url,
                published_at=article.published_at,
                source_document_ids=article.provider_metadata.get(
                    "source_document_ids"
                ),
            )
            for article in result.articles
        ],
    )
    news = []
    for article, event_key in zip(result.articles, event_keys, strict=True):
        metadata = article.provider_metadata
        source_item = metadata.get("source_item", {})
        item = dict(source_item) if isinstance(source_item, dict) else {}
        if relevance := metadata.get("relevance"):
            item["relevance"] = relevance
        for field in (
            "published_at_raw",
            "revised_at",
            "provider_article_id",
            "source_document_ids",
        ):
            value = metadata.get(field)
            if value is not None:
                item[field] = value
        # Always present; null means unknown, never a substitute time.
        precision = metadata.get("published_precision")
        offset = metadata.get("published_offset")
        published = render_publication(
            article.published_at, offset=offset, precision=precision, market=market
        )
        item["published_at"] = published
        item["published_offset"] = (
            offset if published and is_valid_offset(offset) else None
        )
        item["published_precision"] = precision if published else None
        item["first_received_at"] = metadata.get("first_received_at")
        item["event_key"] = event_key.key
        item["event_key_basis"] = event_key.basis
        news.append(item)
    return news


async def handle_get_news(
    symbol: str | int,
    market: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    symbol = _normalize_symbol_input(symbol, market)
    if not symbol:
        raise CallerInputError("symbol is required")

    if market is None:
        if _is_korean_equity_code(symbol):
            market = "kr"
        elif _is_crypto_market(symbol):
            market = "crypto"
        else:
            market = "us"

    normalized_market = normalize_market_with_crypto(market)
    capped_limit = min(max(limit, 1), 50)
    instrument_type = _INSTRUMENT_BY_MARKET.get(normalized_market, "equity_us")

    result = await symbol_news_service.fetch_symbol_news(
        symbol, normalized_market, instrument_type, limit=capped_limit
    )

    if result.status in ("error", "unavailable"):
        payload = _error_payload(
            source=result.provider,
            message=result.error_code or "news_unavailable",
            symbol=symbol,
            instrument_type=instrument_type,
            suggestion=(
                "news lookup failed — retry get_news; a failed lookup is not "
                "evidence that no relevant news exists"
            ),
        )
        payload.update(_news_freshness_fields(result))
        # ROB-1384 — closed failure vocabulary so sessions can distinguish a
        # lookup failure from "no news". error_class carries the raw
        # provider/service detail (e.g. TimeoutError).
        payload["error_code"] = "news_lookup_failed"
        payload["error_class"] = result.error_code
        payload["symbol_state"] = SYMBOL_STATE_FETCH_FAILED
        payload["provider_attempts"] = result.provider_attempts
        return payload

    news = _news_items(result, symbol=symbol, market=normalized_market)
    payload: dict[str, Any] = {
        "symbol": symbol,
        "market": normalized_market,
        "source": result.provider,
        "symbol_state": _news_symbol_state(result),
        "count": len(news),
        "excluded_count": result.excluded_count,
        "news": news,
        **_news_freshness_fields(result),
        "provider_attempts": result.provider_attempts,
    }
    if result.degraded:
        payload["degraded"] = True
        payload["fetch_error"] = result.fetch_error
    if result.parser_skips:
        payload["parser_skips"] = result.parser_skips
    return payload


# ---------------------------------------------------------------------------
# get_holdings_news — cross-market catalyst-headline sweep (ROB-628 P2)
# ---------------------------------------------------------------------------

# Bound the basket so a large portfolio can't explode the fan-out, and bound
# concurrency so the per-symbol fetches don't stall the MCP event loop.
HOLDINGS_NEWS_MAX_SYMBOLS = 30
HOLDINGS_NEWS_CONCURRENCY = 4


def _lean_holdings_news_item(
    article: symbol_news_service.SymbolNewsArticle,
) -> dict[str, Any]:
    """Project a normalized article down to the lean sweep shape."""
    published_at = article.published_at
    return {
        "title": article.title,
        "url": article.canonical_url,
        "source": article.source_name,
        "published_at": published_at.isoformat() if published_at else None,
        "relevance": article.provider_metadata.get("relevance"),
    }


def _infer_holdings_news_market(symbol: str) -> str:
    """Infer 'kr'|'us'|'crypto' for a passed-through symbol (mirrors get_news)."""
    if _is_korean_equity_code(symbol):
        return "kr"
    if _is_crypto_market(symbol):
        return "crypto"
    return "us"


def _safe_float(value: Any) -> float:
    """Best-effort float; unknown/None/garbage -> 0.0 (sorts last, never raises)."""
    try:
        if value is None:
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _holding_priority_key(entry: dict[str, Any]) -> tuple[float, int, str]:
    """ROB-889: sort key for holdings-mode candidates before the 30-cap.

    Orders by cost-basis weight (``quantity * avg_buy_price``) descending so the
    biggest exposures' catalysts survive, with ``order_routable`` breaking ties
    (actionable holdings first) and ``symbol`` as a final deterministic tiebreak.
    Replaces the old arbitrary alphabetical (account, market, symbol) order that
    let front-of-alphabet ETFs crowd out watched names. Cost-basis is used (not
    live market value) so the sweep stays a cheap no-price read."""
    weight = _safe_float(entry.get("_weight"))
    routable_rank = 0 if entry.get("_order_routable") else 1
    return (-weight, routable_rank, str(entry.get("symbol") or ""))


async def _resolve_holdings_news_candidates(
    symbols: list[str] | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Resolve the (symbol, market, name) candidates to sweep.

    Explicit ``symbols`` are normalized and passed through (market inferred per
    symbol, name unknown -> None). When ``symbols`` is omitted, current
    cross-market holdings are resolved through the canonical aggregation entry
    point ``_collect_portfolio_positions`` (KIS KR/US, Upbit, manual, Toss).
    De-dupes on (symbol, market) preserving first occurrence. Never raises.
    Returns ``(candidates, degraded_reason)``.
    """
    seen: set[tuple[str, str]] = set()
    candidates: list[dict[str, Any]] = []

    if symbols is not None:
        for raw in symbols:
            symbol = _normalize_symbol_input(raw, None)
            if not symbol:
                continue
            market = normalize_market_with_crypto(_infer_holdings_news_market(symbol))
            key = (symbol, market)
            if key in seen:
                continue
            seen.add(key)
            candidates.append({"symbol": symbol, "market": market, "name": None})
        return candidates, None

    # Holdings mode. Lazy import keeps the portfolio_holdings dependency (and its
    # broker clients) out of the plain fundamentals import path and avoids any
    # import cycle — mirrors _collect_portfolio_positions' own lazy imports.
    from app.mcp_server.tooling.portfolio_holdings import (
        _account_order_routable,
        _collect_portfolio_positions,
    )

    try:
        positions, errors, _, _ = await _collect_portfolio_positions(
            account=None,
            market=None,
            include_current_price=False,
        )
    except Exception as exc:  # noqa: BLE001 — sweep must stay fail-soft
        return [], f"holdings_resolution_failed: {type(exc).__name__}"

    degraded_reason = (
        f"holdings resolution partial ({len(errors)} source error(s))"
        if errors
        else None
    )

    for position in positions:
        symbol = str(position.get("symbol") or "").strip()
        market = str(position.get("market") or "").strip().lower()
        if not symbol or market not in _INSTRUMENT_BY_MARKET:
            continue
        key = (symbol, market)
        if key in seen:
            continue
        seen.add(key)
        # ROB-889: carry cost-basis weight + routability so the cap keeps the
        # biggest/actionable positions (not the alphabetical front). include_
        # current_price=False nulls live value, but quantity/avg_buy_price
        # survive — a free cost-basis proxy needing no extra price fetch.
        candidates.append(
            {
                "symbol": symbol,
                "market": market,
                "name": position.get("name"),
                "_weight": _safe_float(position.get("quantity"))
                * _safe_float(position.get("avg_buy_price")),
                "_order_routable": _account_order_routable(
                    source=position.get("source"),
                    broker=position.get("broker"),
                ),
            }
        )

    candidates.sort(key=_holding_priority_key)
    return candidates, degraded_reason


async def _get_holdings_news_impl(
    symbols: list[str] | None = None,
    limit_per_symbol: int = 5,
) -> dict[str, Any]:
    """Sweep recent catalyst headlines for a basket of symbols in one call.

    ``symbols`` passed -> swept as-is (cross-market, market inferred per symbol);
    omitted -> current cross-market holdings are resolved and swept. Capped at
    HOLDINGS_NEWS_MAX_SYMBOLS; per-symbol fetch failures are isolated to that
    row (never abort the sweep). Lean rows mirror get_news but trimmed.
    """
    capped_limit = min(max(int(limit_per_symbol), 1), 50)

    candidates, resolution_degraded = await _resolve_holdings_news_candidates(symbols)

    symbols_requested = [entry["symbol"] for entry in candidates]
    degraded_reasons: list[str] = []
    if resolution_degraded:
        degraded_reasons.append(resolution_degraded)

    if len(candidates) > HOLDINGS_NEWS_MAX_SYMBOLS:
        degraded_reasons.append(
            f"resolved {len(candidates)} symbols; swept the top "
            f"{HOLDINGS_NEWS_MAX_SYMBOLS} by holding size (routable first) — "
            f"pass a narrower symbols list to sweep specific names"
        )
        candidates = candidates[:HOLDINGS_NEWS_MAX_SYMBOLS]

    symbols_resolved = [entry["symbol"] for entry in candidates]

    semaphore = asyncio.Semaphore(HOLDINGS_NEWS_CONCURRENCY)

    async def _fetch_one(entry: dict[str, Any]) -> dict[str, Any]:
        symbol = entry["symbol"]
        market = entry["market"]
        instrument_type = _INSTRUMENT_BY_MARKET.get(market, "equity_us")
        row: dict[str, Any] = {
            "symbol": symbol,
            "name": entry["name"],
            "market": market,
            "status": "error",
            "news": [],
        }
        async with semaphore:
            try:
                result = await symbol_news_service.fetch_symbol_news(
                    symbol, market, instrument_type, limit=capped_limit
                )
            except Exception as exc:  # noqa: BLE001 — one bad symbol mustn't kill the sweep
                row["degraded_reason"] = type(exc).__name__
                return row
        row["status"] = result.status
        row["news"] = [_lean_holdings_news_item(a) for a in result.articles]
        if result.status in ("error", "unavailable"):
            row["degraded_reason"] = result.error_code or "news_unavailable"
        elif result.degraded:
            row["degraded_reason"] = result.fetch_error or "degraded"
        if result.degraded or result.status in ("error", "unavailable"):
            # A degraded row can still serve stale cache with status="ok";
            # without these the sweep silently presents it as fresh (#904).
            freshness = _news_freshness_fields(result)
            row["data_state"] = freshness["data_state"]
            row["stale"] = freshness["stale"]
            row["fetched_at"] = freshness["fetched_at"]
            row["data_age_seconds"] = freshness["data_age_seconds"]
        return row

    results = await asyncio.gather(*[_fetch_one(entry) for entry in candidates])

    payload: dict[str, Any] = {
        "symbols_requested": symbols_requested,
        "symbols_resolved": symbols_resolved,
        "count": len(results),
        "results": list(results),
    }
    if degraded_reasons:
        payload["degraded_reason"] = "; ".join(degraded_reasons)
    return payload
