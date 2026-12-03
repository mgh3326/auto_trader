# app/services/symbol_news_service.py
"""Unified on-demand symbol news service (ROB-423 PR1).

Single normalized seam over the service-layer provider fetchers
(``naver_finance.fetch_news``, ``finnhub_news.fetch_news_finnhub``). Consumed by
the ``get_news`` MCP tool, the snapshot-backed news collector, and (via a thin
shim) the legacy research news path. No MCP imports, no LLM, no order/broker
surface. Each article keeps the provider's original item in
``provider_metadata["source_item"]`` so byte-compatible envelopes can be rebuilt.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.core.db import AsyncSessionLocal
from app.services import naver_finance, symbol_news_store
from app.services.finnhub_news import fetch_news_finnhub
from app.services.symbol_news_store import FeedArticleInput, StoredSymbolNews

logger = logging.getLogger(__name__)

_INSTRUMENT_BY_MARKET = {"kr": "equity_kr", "us": "equity_us", "crypto": "crypto"}


@dataclass(frozen=True)
class SymbolNewsArticle:
    provider: str
    market: str
    symbol: str
    external_article_id: str | None
    title: str
    source_name: str | None
    canonical_url: str
    summary: str | None
    published_at: datetime | None
    fetched_at: datetime | None
    related_symbols: list[str] = field(default_factory=list)
    provider_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SymbolNewsFetchResult:
    symbol: str
    market: str
    provider: str
    status: str  # ok | empty | unavailable | error
    requested_limit: int
    returned_count: int
    articles: list[SymbolNewsArticle]
    error_code: str | None = None
    excluded_count: int = 0
    degraded: bool = False
    fetch_error: str | None = None
    fetched_at: datetime | None = None
    cache_hit: bool = False
    fallback_source: str | None = None
    provider_provenance: list[dict[str, str | None]] = field(default_factory=list)
    # Provider-parse drops counted by reason (missing_title, missing_url, ...).
    parser_skips: dict[str, int] | None = None
    # The provider answered but every row it sent was dropped as unreadable:
    # a collection failure, not an empty news window (hk 6968).
    provider_unreadable: bool = False
    provider_attempts: int = 0


@dataclass(frozen=True)
class _PersistedNewsLoad:
    articles: list[SymbolNewsArticle]
    excluded_count: int
    cache_contributed: bool


@dataclass(frozen=True)
class _ProviderNewsFetch:
    articles: list[SymbolNewsArticle]
    fetched_at: datetime
    skipped: dict[str, int] = field(default_factory=dict)


def _utcnow() -> datetime:
    return datetime.now(tz=UTC)


# Freshness window shared by every consumer of this service (#904): get_news
# data_state, the news_stage stale-degraded gate, the holdings sweep rows and
# the snapshot collector all judge staleness against the same 3h line.
NEWS_FRESHNESS_MAX_AGE_SECONDS = 180 * 60


def news_fetch_is_stale(
    fetched_at: datetime | None, *, now: datetime | None = None
) -> bool:
    """Served content older than the freshness window counts as stale.

    A missing timestamp is treated as stale — absence of provenance is not
    freshness.
    """
    if fetched_at is None:
        return True
    aware = fetched_at if fetched_at.tzinfo else fetched_at.replace(tzinfo=UTC)
    observed = now or _utcnow()
    return (observed - aware).total_seconds() > NEWS_FRESHNESS_MAX_AGE_SECONDS


def _all_rows_unreadable(
    articles: list[SymbolNewsArticle], skipped: dict[str, int]
) -> bool:
    return not articles and any(reason != "duplicate" for reason in skipped)


def _article_publication(article: SymbolNewsArticle, market: str) -> dict[str, Any]:
    """Publication columns derived from one provider item (store and response)."""
    from app.services.kr_news_collector import parse_publish_time

    source_item = article.provider_metadata.get("source_item") or {}
    raw_time = source_item.get("datetime_raw", source_item.get("datetime"))
    if market == "kr":
        parsed = parse_publish_time(raw_time)
        published_raw = parsed.raw
        precision = parsed.precision
        published_at = parsed.value or article.published_at
        published_offset = "+09:00"
    else:
        published_raw = str(raw_time) if raw_time is not None else None
        precision = "second" if article.published_at else None
        published_at = article.published_at
        published_offset = "+00:00" if published_at else None
    return {
        "published_at_raw": published_raw,
        "published_precision": precision,
        "published_at": published_at,
        "published_offset": published_offset,
    }


def _uncached_article(
    article: SymbolNewsArticle, symbol: str, market: str
) -> SymbolNewsArticle:
    """Shape a provider article served without the store (DB unavailable).

    First receipt is unknown here: this fetch need not be the first one.
    """
    from app.services.news_payload_normalizer import extract_source_document_ids

    publication = _article_publication(article, market)
    del publication["published_at"]  # ``article.published_at`` already carries it
    return replace(
        article,
        provider_metadata={
            **article.provider_metadata,
            **publication,
            "first_received_at": None,
            "source_document_ids": extract_source_document_ids(
                article.provider_metadata.get("source_item") or {}
            ),
            "relevance": {
                **_PENDING_RELEVANCE,
                "hints": _store_hints(symbol, market, article.title),
            },
        },
    )


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _oldest_fetched_at(
    articles: list[SymbolNewsArticle],
    *,
    empty_default: datetime | None = None,
) -> datetime | None:
    values = [
        aware
        for article in articles
        if (aware := _aware_utc(article.fetched_at)) is not None
    ]
    return min(values) if values else _aware_utc(empty_default)


def _provenance(
    provider: str,
    *,
    served_by: str | None,
    mode: str,
    status: str,
    error_code: str | None = None,
) -> list[dict[str, str | None]]:
    return [
        {
            "provider": provider,
            "served_by": served_by,
            "mode": mode,
            "status": status,
            "error_code": error_code,
        }
    ]


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        pass
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None


def _naver_external_id(url: str) -> str | None:
    """``officeId:articleId`` from a Naver news URL, else None.

    Handles both the legacy ``?article_id=&office_id=`` query form and the
    current ``/article/{officeId}/{articleId}`` path form served by
    n.news.naver.com / m.stock.naver.com mobile links (#904).
    """
    try:
        parsed = urlparse(url)
        q = parse_qs(parsed.query)
    except ValueError:
        return None
    article_id = (q.get("article_id") or [None])[0]
    office_id = (q.get("office_id") or [None])[0]
    if office_id and article_id:
        return f"{office_id}:{article_id}"
    if article_id:
        return article_id
    path_match = re.search(r"/article/([0-9A-Za-z]+)/([0-9A-Za-z]+)", parsed.path)
    if path_match:
        return f"{path_match.group(1)}:{path_match.group(2)}"
    return None


def _url_hash(url: str) -> str | None:
    if not url:
        return None
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


_PENDING_RELEVANCE: dict[str, Any] = {
    "status": "pending",
    "relationship": None,
    "relevance": None,
    "price_relevance": None,
    "score": None,
    "reason": None,
    "judged_by": None,
    "judged_at": None,
    "hints": None,
}


def _store_hints(symbol: str, market: str, title: str) -> dict[str, Any] | None:
    from app.services.symbol_news_relevance import build_relevance_hints

    return build_relevance_hints(symbol=symbol, market=market, title=title)


def symbol_news_store_hints(symbol: str, title: str) -> dict[str, Any] | None:
    """KR 호환 래퍼 (기존 외부 사용처 보존)."""
    return _store_hints(symbol, "kr", title)


def _naver_item_external_id(raw: dict[str, Any], url: str) -> str | None:
    """Prefer the provider's structured ids; fall back to parsing the URL."""
    office_id = raw.get("officeId")
    article_id = raw.get("articleId")
    if office_id and article_id:
        return f"{office_id}:{article_id}"
    return _naver_external_id(url) or (str(raw["id"]) if raw.get("id") else None)


async def _fetch_naver(symbol: str, limit: int) -> _ProviderNewsFetch:
    """Pure normalize: URL dedupe only — no filtering, no relevance verdicts."""
    feed = await naver_finance.fetch_stock_news(symbol, limit=limit)
    # Acquisition time exists only after the provider successfully returned.
    fetched_at = _utcnow()
    out: list[SymbolNewsArticle] = []
    seen_urls: set[str] = set()
    for raw in feed.items:
        url = (raw.get("url") or "").strip()
        title = (raw.get("title") or "").strip()
        if not url or not title:
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        out.append(
            SymbolNewsArticle(
                provider="naver",
                market="kr",
                symbol=symbol,
                external_article_id=_naver_item_external_id(raw, url),
                title=title,
                source_name=raw.get("source") or None,
                canonical_url=url,
                summary=None,
                published_at=_parse_dt(raw.get("datetime")),
                fetched_at=fetched_at,
                related_symbols=[],
                provider_metadata={"source_item": raw},
            )
        )
    return _ProviderNewsFetch(out, fetched_at, skipped=dict(feed.skipped))


def _stored_to_article(
    row: StoredSymbolNews,
    *,
    provider: str,
    market: str,
    symbol: str,
    fetched_at: datetime | None,
    raw_by_url: dict[str, Any],
) -> SymbolNewsArticle:
    source_item = raw_by_url.get(row.url) or {
        "title": row.title,
        "url": row.url,
        "source": row.source or "",
        "datetime": row.published_at.isoformat() if row.published_at else None,
        **({"summary": row.summary or ""} if provider == "finnhub" else {}),
    }
    external_id = row.provider_article_id or (
        _naver_external_id(row.url) if provider == "naver" else _url_hash(row.url)
    )
    related = []
    if source_item and "related" in source_item:
        related_raw = source_item.get("related") or ""
        related = [s for s in str(related_raw).split(",") if s]
    sentiment = source_item.get("sentiment") if source_item else None

    # A row present in this provider response was acquired again now. A row
    # reconstructed only from the canonical DB must retain its original
    # acquisition time; using the current retry time would freshness-launder a
    # cache fallback (ROB-1048).
    article_fetched_at = (
        fetched_at if row.url in raw_by_url else _aware_utc(row.fetched_at)
    )
    return SymbolNewsArticle(
        provider=provider,
        market=market,
        symbol=symbol,
        external_article_id=external_id,
        title=row.title,
        source_name=row.source,
        canonical_url=row.url,
        summary=row.summary if provider == "finnhub" else None,
        published_at=row.published_at,
        fetched_at=article_fetched_at,
        related_symbols=related,
        provider_metadata={
            "source_item": source_item,
            "relevance": row.relevance,
            "published_at_raw": row.published_at_raw,
            "published_offset": row.published_offset,
            "published_precision": row.published_precision,
            "first_received_at": row.first_received_at.isoformat()
            if row.first_received_at
            else None,
            "revised_at": row.revised_at.isoformat() if row.revised_at else None,
            "provider_article_id": row.provider_article_id,
            "source_document_ids": row.source_document_ids,
            **({"sentiment": sentiment} if provider == "finnhub" else {}),
        },
    )


async def _persist_and_load(
    symbol: str,
    market: str,
    provider: str,
    feed_source: str,
    fetched: list[SymbolNewsArticle],
    limit: int,
    fetched_at: datetime | None,
) -> _PersistedNewsLoad | None:
    """Persist this window then serve canonical DB state. None → DB unavailable."""
    try:
        async with AsyncSessionLocal() as db:
            if fetched:
                from app.services.news_payload_normalizer import (
                    extract_source_document_ids,
                )

                def to_feed_input(article: SymbolNewsArticle) -> FeedArticleInput:
                    source_item = article.provider_metadata.get("source_item") or {}
                    publication = _article_publication(article, market)
                    published_at = publication["published_at"]
                    return FeedArticleInput(
                        url=article.canonical_url,
                        title=article.title,
                        source=article.source_name,
                        summary=article.summary,
                        published_at_reason=None
                        if published_at is not None
                        else "unparseable",
                        provider_article_id=article.external_article_id,
                        source_document_ids=extract_source_document_ids(source_item),
                        **publication,
                    )

                await symbol_news_store.upsert_feed_articles(
                    db,
                    market,
                    symbol,
                    [to_feed_input(article) for article in fetched],
                    feed_source=feed_source,
                )
            stored, excluded_count = await symbol_news_store.load_symbol_news(
                db, symbol, market, limit
            )
    except Exception as exc:  # noqa: BLE001 — cache layer must not kill the tool
        logger.warning(
            "symbol_news_service: store unavailable, degrading: "
            "market=%s symbol=%s err=%s",
            market,
            symbol,
            exc,
        )
        return None
    raw_by_url = {
        a.canonical_url: a.provider_metadata.get("source_item") for a in fetched
    }
    articles = [
        _stored_to_article(
            row,
            provider=provider,
            market=market,
            symbol=symbol,
            fetched_at=fetched_at,
            raw_by_url=raw_by_url,
        )
        for row in stored
    ]
    return _PersistedNewsLoad(
        articles=articles,
        excluded_count=excluded_count,
        cache_contributed=any(row.url not in raw_by_url for row in stored),
    )


async def _fetch_finnhub(
    symbol: str,
    market: str,
    limit: int,
    *,
    on_attempt: Any | None = None,
) -> _ProviderNewsFetch:
    payload = await fetch_news_finnhub(
        symbol, market, limit, on_attempt=on_attempt
    )
    # Finnhub owns its retry loop; stamp only after its successful final return.
    fetched_at = _utcnow()
    out: list[SymbolNewsArticle] = []
    skipped: dict[str, int] = {}
    for raw in payload.get("news") or []:
        url = (raw.get("url") or "").strip()
        title = (raw.get("title") or "").strip()
        if not url or not title:
            reason = "missing_url" if not url else "missing_title"
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        related_raw = raw.get("related") or ""
        related = [s for s in str(related_raw).split(",") if s]
        out.append(
            SymbolNewsArticle(
                provider="finnhub",
                market=market,
                symbol=symbol,
                external_article_id=str(raw.get("id") or "") or _url_hash(url),
                title=title,
                source_name=raw.get("source") or None,
                canonical_url=url,
                summary=raw.get("summary") or None,
                published_at=_parse_dt(raw.get("datetime")),
                fetched_at=fetched_at,
                related_symbols=related,
                provider_metadata={
                    "sentiment": raw.get("sentiment"),
                    "related": related_raw,
                    "source_item": raw,
                },
            )
        )
    return _ProviderNewsFetch(out, fetched_at, skipped=skipped)


async def fetch_symbol_news(
    symbol: str,
    market: str,
    instrument_type: str | None = None,
    *,
    limit: int = 20,
    timeout_s: float = 5.0,
) -> SymbolNewsFetchResult:
    """On-demand normalized news for one symbol. Fail-soft (never raises)."""
    market = (market or "").lower()
    provider = "naver" if market == "kr" else "finnhub"

    if market == "kr":
        fetched: list[SymbolNewsArticle] | None
        fetched_at: datetime | None = None
        fetch_error: str | None = None
        parser_skips: dict[str, int] | None = None
        unreadable = False
        provider_attempts = 0
        try:
            provider_attempts = 1
            provider_fetch = await asyncio.wait_for(
                _fetch_naver(symbol, limit), timeout=timeout_s
            )
            fetched = provider_fetch.articles
            fetched_at = provider_fetch.fetched_at
            parser_skips = provider_fetch.skipped or None
            unreadable = _all_rows_unreadable(fetched, provider_fetch.skipped)
        except Exception as exc:  # noqa: BLE001 — fall back to DB cache
            logger.warning(
                "symbol_news_service: naver fetch failed: symbol=%s err=%s",
                symbol,
                exc,
            )
            fetched = None
            # Keep the terminal status in the surfaced error — "HTTPStatusError"
            # alone hid that the retired endpoint answers 410 Gone (#904).
            fetch_error = (
                f"{type(exc).__name__}:{exc.response.status_code}"
                if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None
                else type(exc).__name__
            )

        persisted = await _persist_and_load(
            symbol,
            "kr",
            "naver",
            symbol_news_store.KR_FEED_SOURCE,
            fetched or [],
            limit,
            fetched_at,
        )
        if persisted is not None:
            articles = persisted.articles
            excluded_count = persisted.excluded_count
            if fetched is None and not articles:
                return SymbolNewsFetchResult(
                    symbol,
                    market,
                    provider,
                    "error",
                    limit,
                    0,
                    [],
                    fetch_error or "naver_fetch_failed",
                    fetched_at=None,
                    provider_provenance=_provenance(
                        provider,
                        served_by=None,
                        mode="none",
                        status="error",
                        error_code=fetch_error or "naver_fetch_failed",
                    ),
                    provider_attempts=provider_attempts,
                )
            status = "ok" if articles else "empty"
            if fetched is None:
                mode = "fallback"
                provenance_status = "error"
                served_by = "news_articles"
            elif persisted.cache_contributed:
                live_urls = {article.canonical_url for article in fetched}
                mode = (
                    "mixed"
                    if any(article.canonical_url in live_urls for article in articles)
                    else "cache"
                )
                provenance_status = "ok" if fetched else "empty"
                served_by = "news_articles"
            else:
                mode = "live"
                provenance_status = "ok" if fetched else "empty"
                served_by = provider
            return SymbolNewsFetchResult(
                symbol,
                market,
                provider,
                status,
                limit,
                len(articles),
                articles,
                None,
                excluded_count=excluded_count,
                degraded=fetched is None,
                fetch_error=fetch_error,
                fetched_at=_oldest_fetched_at(
                    articles,
                    empty_default=fetched_at if fetched is not None else None,
                ),
                cache_hit=fetched is None or persisted.cache_contributed,
                fallback_source=(
                    "news_articles"
                    if fetched is None or persisted.cache_contributed
                    else None
                ),
                provider_provenance=_provenance(
                    provider,
                    served_by=served_by,
                    mode=mode,
                    status=provenance_status,
                    error_code=fetch_error,
                ),
                parser_skips=parser_skips,
                provider_unreadable=unreadable,
                provider_attempts=provider_attempts,
            )
        # DB 불가 — 기존 on-demand 동작으로 degrade (전부 pending 표시)
        if fetched is None:
            return SymbolNewsFetchResult(
                symbol,
                market,
                provider,
                "error",
                limit,
                0,
                [],
                fetch_error or "naver_fetch_failed",
                fetched_at=None,
                provider_provenance=_provenance(
                    provider,
                    served_by=None,
                    mode="none",
                    status="error",
                    error_code=fetch_error or "naver_fetch_failed",
                ),
                provider_attempts=provider_attempts,
            )
        articles = [_uncached_article(a, symbol, "kr") for a in fetched]
        status = "ok" if articles else "empty"
        return SymbolNewsFetchResult(
            symbol,
            market,
            provider,
            status,
            limit,
            len(articles),
            articles,
            None,
            fetched_at=_oldest_fetched_at(articles, empty_default=fetched_at),
            provider_provenance=_provenance(
                provider,
                served_by=provider,
                mode="live",
                status=status,
            ),
            parser_skips=parser_skips,
            provider_unreadable=unreadable,
            provider_attempts=provider_attempts,
        )

    if market not in ("us", "crypto"):
        return SymbolNewsFetchResult(
            symbol,
            market,
            provider,
            "unavailable",
            limit,
            0,
            [],
            "unsupported_market",
            fetched_at=None,
            provider_provenance=_provenance(
                provider,
                served_by=None,
                mode="none",
                status="unavailable",
                error_code="unsupported_market",
            ),
        )

    finnhub_fetched: list[SymbolNewsArticle] | None
    fetched_at = None
    finnhub_error: str | None = None
    finnhub_skips: dict[str, int] | None = None
    unreadable = False
    provider_attempts = 0

    def increment_attempts() -> None:
        nonlocal provider_attempts
        provider_attempts += 1

    try:
        # ROB-510: 재시도/시도당 타임아웃은 fetch_news_finnhub가 소유 —
        # 외곽 wait_for를 두면 재시도가 무력화된다.
        provider_fetch = await _fetch_finnhub(
            symbol, market, limit, on_attempt=lambda: increment_attempts()
        )
        finnhub_fetched = provider_fetch.articles
        fetched_at = provider_fetch.fetched_at
        finnhub_skips = provider_fetch.skipped or None
        unreadable = _all_rows_unreadable(finnhub_fetched, provider_fetch.skipped)
    except Exception as exc:  # noqa: BLE001 — fall back to DB cache
        logger.warning(
            "symbol_news_service: finnhub fetch failed: symbol=%s market=%s err=%s",
            symbol,
            market,
            exc,
        )
        finnhub_fetched = None
        finnhub_error = type(exc).__name__

    feed_source = (
        symbol_news_store.FINNHUB_GENERAL_FEED_SOURCE
        if market == "crypto"
        else symbol_news_store.FINNHUB_COMPANY_FEED_SOURCE
    )
    persisted = await _persist_and_load(
        symbol,
        market,
        "finnhub",
        feed_source,
        finnhub_fetched or [],
        limit,
        fetched_at,
    )
    if persisted is not None:
        articles = persisted.articles
        excluded_count = persisted.excluded_count
        if finnhub_fetched is None and not articles:
            return SymbolNewsFetchResult(
                symbol,
                market,
                provider,
                "error",
                limit,
                0,
                [],
                finnhub_error or "finnhub_fetch_failed",
                fetched_at=None,
                provider_provenance=_provenance(
                    provider,
                    served_by=None,
                    mode="none",
                    status="error",
                    error_code=finnhub_error or "finnhub_fetch_failed",
                ),
                provider_attempts=provider_attempts,
            )
        status = "ok" if articles else "empty"
        if finnhub_fetched is None:
            mode = "fallback"
            provenance_status = "error"
            served_by = "news_articles"
        elif persisted.cache_contributed:
            live_urls = {article.canonical_url for article in finnhub_fetched}
            mode = (
                "mixed"
                if any(article.canonical_url in live_urls for article in articles)
                else "cache"
            )
            provenance_status = "ok" if finnhub_fetched else "empty"
            served_by = "news_articles"
        else:
            mode = "live"
            provenance_status = "ok" if finnhub_fetched else "empty"
            served_by = provider
        return SymbolNewsFetchResult(
            symbol,
            market,
            provider,
            status,
            limit,
            len(articles),
            articles,
            None,
            excluded_count=excluded_count,
            degraded=finnhub_fetched is None,
            fetch_error=finnhub_error,
            fetched_at=_oldest_fetched_at(
                articles,
                empty_default=fetched_at if finnhub_fetched is not None else None,
            ),
            cache_hit=finnhub_fetched is None or persisted.cache_contributed,
            fallback_source=(
                "news_articles"
                if finnhub_fetched is None or persisted.cache_contributed
                else None
            ),
            provider_provenance=_provenance(
                provider,
                served_by=served_by,
                mode=mode,
                status=provenance_status,
                error_code=finnhub_error,
            ),
            parser_skips=finnhub_skips,
            provider_unreadable=unreadable,
            provider_attempts=provider_attempts,
        )
    # DB 불가 — 기존 on-demand 동작으로 degrade (전부 pending 표시)
    if finnhub_fetched is None:
        return SymbolNewsFetchResult(
            symbol,
            market,
            provider,
            "error",
            limit,
            0,
            [],
            finnhub_error or "finnhub_fetch_failed",
            fetched_at=None,
            provider_provenance=_provenance(
                provider,
                served_by=None,
                mode="none",
                status="error",
                error_code=finnhub_error or "finnhub_fetch_failed",
            ),
                provider_attempts=provider_attempts,
        )
    articles = [_uncached_article(a, symbol, market) for a in finnhub_fetched]
    status = "ok" if articles else "empty"
    return SymbolNewsFetchResult(
        symbol,
        market,
        provider,
        status,
        limit,
        len(articles),
        articles,
        None,
        fetched_at=_oldest_fetched_at(articles, empty_default=fetched_at),
        provider_provenance=_provenance(
            provider,
            served_by=provider,
            mode="live",
            status=status,
        ),
        parser_skips=finnhub_skips,
        provider_unreadable=unreadable,
            provider_attempts=provider_attempts,
    )
