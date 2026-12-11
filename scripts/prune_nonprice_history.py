"""Operator CLI: prune retired non-price history rows (hk 5751, hk 8672).

Preview by default. ``--commit`` deletes in bounded batches; every batch is its
own transaction, the run is resumable (it walks ids forward from the last
batch), and a second run is a no-op once nothing matches.

Categories (the default mode)
- ``news``: 22 retired ``news_articles.feed_source`` keys, including the ended
  ``http_naver_stock_aggregate`` (operator decision dr-8670-1, hk 8670: delete,
  no hold) and the ended ``research_on_demand_naver`` / ``research_on_demand_finnhub``.
  Their dependents (``symbol_news_relevance``, ``news_article_related_symbols``,
  ``news_analysis_results``) are deleted first in the same batch transaction.
  The schema also declares these as ON DELETE CASCADE; the explicit delete keeps
  the counts honest and the order visible.
- ``market_events``: three retired ``(source, category, market)`` triples, with
  their ``market_event_values`` rows and their ``market_event_ingestion_partitions``
  rows.
- ``toss_valuation``: ``market_valuation_snapshots`` rows with
  ``source='toss_openapi'`` that a strictly newer Toss row of the same
  ``(market, symbol)`` supersedes. Latest row per symbol is kept.

Retention mode (``--retention``, hk 8672): a separate, explicit mode with the
same preview/commit contract. It runs only two categories:
- ``news_retention``: ``news_articles`` older than 30 days by the effective
  seen time (``first_received_at``, falling back to ``created_at`` read as UTC
  when it is NULL). ``http_naver_mstock_mainnews`` is kept 90 days. An article
  that has a ``symbol_news_relevance`` row with status ``confirmed`` or
  ``excluded`` is never deleted. Pending links of a deleted article are deleted
  with it, in the same batch transaction.
- ``news_ingestion_runs``: rows older than 30 days by ``created_at``, except the
  newest row of each market, which is always kept.

Kept, never selected: news ``naver_item_news``, ``finnhub_company_news``,
``finnhub_general_news``; market events ``dart`` and ``finnhub``; valuation
``naver_finance`` and ``tvscreener`` rows.

The CLI prints counts only. It never prints URLs, titles, symbols or payloads.
It is not scheduled. The design session runs it on the pi after deploy, then
VACUUMs.

Usage::

    uv run python -m scripts.prune_nonprice_history --database-url-env NAME
    uv run python -m scripts.prune_nonprice_history --database-url-env NAME --commit
    uv run python -m scripts.prune_nonprice_history --database-url-env NAME --retention
    uv run python -m scripts.prune_nonprice_history --database-url-env NAME --retention --commit

Exit codes: 0 preview or commit finished, 1 input or database error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.market_events import (
    MarketEvent,
    MarketEventIngestionPartition,
    MarketEventValue,
)
from app.models.market_valuation_snapshot import MarketValuationSnapshot
from app.models.news import (
    NewsAnalysisResult,
    NewsArticle,
    NewsArticleRelatedSymbol,
    NewsIngestionRun,
)
from app.models.symbol_news_relevance import SymbolNewsRelevance
from app.services.market_valuation_snapshots.repository import superseded_by_newer_row

EXIT_OK = 0
EXIT_ERROR = 1

DEFAULT_BATCH_SIZE = 5000
MAX_BATCH_SIZE = 10_000  # asyncpg caps one statement at 32,767 bind parameters

TOSS_VALUATION_SOURCE = "toss_openapi"

NEWS_RETIRED_FEEDS: tuple[str, ...] = (
    "rss_yahoo_finance_topstories",
    "http_naver_stock_aggregate",
    "browser_naver_mainnews",
    "rss_cnbc_us_markets",
    "browser_naver_research_company",
    "rss_marketwatch_topstories",
    "rss_cointelegraph",
    "rss_coindesk",
    "browser_naver_research",
    "browser_naver_research_industry",
    "rss_decrypt",
    "browser_naver_research_invest",
    "rss_bitcoin_magazine",
    "browser_naver_research_economy",
    "browser_investing_news",
    "browser_cnbc_news",
    "rss_cnbc_earnings",
    "rss_fed_press",
    "rss_cnbc_finance",
    "http_tvscreener_news_kr",
    "research_on_demand_naver",
    "research_on_demand_finnhub",
)
NEWS_KEPT_FEEDS: tuple[str, ...] = (
    "naver_item_news",
    "finnhub_company_news",
    "finnhub_general_news",
)

# Retention (hk 8672, operator decision dr-8670-1). Module constants on purpose:
# the operator changes them by PR, never by environment.
RETENTION_DAYS = 30
MAINNEWS_FEED = "http_naver_mstock_mainnews"
MAINNEWS_RETENTION_DAYS = 90
# Judged links that protect an article from retention. ``pending`` is not judged.
PROTECTED_RELEVANCE_STATUSES: tuple[str, ...] = ("confirmed", "excluded")

MARKET_EVENT_RETIRED_TRIPLES: tuple[tuple[str, str, str], ...] = (
    ("tradingview", "economic", "global"),
    ("forexfactory", "economic", "global"),
    ("wisefn", "earnings", "kr"),
)

CATEGORY_NEWS = "news"
CATEGORY_MARKET_EVENTS = "market_events"
CATEGORY_TOSS_VALUATION = "toss_valuation"
ALL_CATEGORIES: tuple[str, ...] = (
    CATEGORY_NEWS,
    CATEGORY_MARKET_EVENTS,
    CATEGORY_TOSS_VALUATION,
)
# ``--retention`` mode only; not part of ALL_CATEGORIES (hk 8672).
CATEGORY_NEWS_RETENTION = "news_retention"
CATEGORY_NEWS_INGESTION_RUNS = "news_ingestion_runs"
RETENTION_CATEGORIES: tuple[str, ...] = (
    CATEGORY_NEWS_RETENTION,
    CATEGORY_NEWS_INGESTION_RUNS,
)

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class PruneInputError(ValueError):
    """Invalid arguments or an invalid database URL."""


# ---------------------------------------------------------------------------
# Pure selection (unit-tested, no database)
# ---------------------------------------------------------------------------


def news_feeds_to_delete() -> tuple[str, ...]:
    """Every retired news feed, in declaration order (hk 8672: no held feed)."""

    return tuple(NEWS_RETIRED_FEEDS)


def assert_selection_disjoint_from_keep() -> None:
    """Fail fast if a kept feed or triple is ever added to a delete list."""

    overlap = set(NEWS_RETIRED_FEEDS) & set(NEWS_KEPT_FEEDS)
    if overlap:
        raise AssertionError(
            f"retired news feeds overlap kept feeds: {sorted(overlap)}"
        )
    if len(set(NEWS_RETIRED_FEEDS)) != len(NEWS_RETIRED_FEEDS):
        raise AssertionError("duplicate retired news feed")
    if len(set(MARKET_EVENT_RETIRED_TRIPLES)) != len(MARKET_EVENT_RETIRED_TRIPLES):
        raise AssertionError("duplicate retired market event triple")
    if MAINNEWS_FEED in NEWS_RETIRED_FEEDS:
        raise AssertionError("the mainnews feed is kept by retention, never retired")


assert_selection_disjoint_from_keep()


def batch_size_or_raise(value: int) -> int:
    if not 1 <= value <= MAX_BATCH_SIZE:
        raise PruneInputError(f"--batch-size must be between 1 and {MAX_BATCH_SIZE}")
    return value


@dataclass(frozen=True)
class RetentionCutoffs:
    """Rows strictly older than these instants are expired.

    ``general`` applies to every news article except the mainnews feed and to
    ``news_ingestion_runs``; ``mainnews`` applies to ``http_naver_mstock_mainnews``.
    Both are aware UTC.
    """

    general: datetime
    mainnews: datetime

    def as_report(self) -> dict[str, str]:
        return {
            "news_general_before": self.general.isoformat(),
            "news_mainnews_before": self.mainnews.isoformat(),
        }


def retention_cutoffs(now: datetime) -> RetentionCutoffs:
    """Cutoffs for ``now``. A naive ``now`` is refused: it has no defined zone."""

    if now.tzinfo is None or now.utcoffset() is None:
        raise PruneInputError("retention needs a timezone-aware 'now'")
    now_utc = now.astimezone(UTC)
    return RetentionCutoffs(
        general=now_utc - timedelta(days=RETENTION_DAYS),
        mainnews=now_utc - timedelta(days=MAINNEWS_RETENTION_DAYS),
    )


# ---------------------------------------------------------------------------
# Batched execution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StepResult:
    """One committed batch. ``selected`` 0 means the category is exhausted."""

    selected: int
    deleted: int
    last_id: int | None
    dependents: dict[str, int] = field(default_factory=dict)


StepFn = Callable[[int, int], Awaitable[StepResult]]


@dataclass(frozen=True)
class PruneScope:
    """Narrows a commit to rows the caller owns. The operator CLI never sets it.

    The default (all None) means every row in the retired lists. The database
    test sets ``marker`` and ``partition_dates`` so it deletes only its own
    fixture rows on the shared test database (review r2 on shard-2).
    """

    marker: str | None = None
    partition_dates: frozenset[date] | None = None


async def run_batches(step: StepFn, batch_size: int) -> tuple[int, dict[str, int], int]:
    """Walk ids forward one committed batch at a time until nothing is selected.

    Returns ``(total_deleted, dependent_totals, batches)``. A batch whose
    deleted-row count differs from its selected-id count is a race or a bug; the
    step's transaction has already rolled back, so raise instead of continuing.
    """

    after = 0
    total = 0
    batches = 0
    dependent_totals: dict[str, int] = {}
    while True:
        result = await step(after, batch_size)
        if result.last_id is None:
            break
        if result.selected > batch_size:
            raise RuntimeError("batch exceeded its bound")
        if result.deleted != result.selected:
            raise RuntimeError(
                f"batch deleted {result.deleted} of {result.selected} selected rows"
            )
        if result.last_id is None or result.last_id <= after:
            raise RuntimeError("batch cursor did not advance")
        total += result.deleted
        batches += 1
        for name, count in result.dependents.items():
            dependent_totals[name] = dependent_totals.get(name, 0) + count
        after = result.last_id
    return total, dependent_totals, batches


# ---------------------------------------------------------------------------
# Database steps (each batch = one transaction)
# ---------------------------------------------------------------------------


def _news_scope(scope: PruneScope) -> list[sa.ColumnElement[bool]]:
    return [NewsArticle.url.contains(scope.marker)] if scope.marker else []


def _market_event_scope(scope: PruneScope) -> list[sa.ColumnElement[bool]]:
    if not scope.marker:
        return []
    return [MarketEvent.source_event_id.contains(scope.marker)]


def _partition_scope(scope: PruneScope) -> list[sa.ColumnElement[bool]]:
    if scope.partition_dates is None:
        return []
    return [
        MarketEventIngestionPartition.partition_date.in_(sorted(scope.partition_dates))
    ]


def _toss_scope(scope: PruneScope) -> list[sa.ColumnElement[bool]]:
    return (
        [MarketValuationSnapshot.symbol.contains(scope.marker)] if scope.marker else []
    )


def _require_all_deleted(selected: int, deleted: int) -> None:
    """Raised inside the batch transaction, so a mismatch rolls the batch back."""

    if deleted != selected:
        raise RuntimeError(f"batch deleted {deleted} of {selected} selected rows")


def _retained_link_exists() -> sa.ColumnElement[bool]:
    """True for an article that a retained feed also links (review r1 #2).

    ``symbol_news_store`` keeps the first article row on URL conflict and records
    the current feed on the link, so a retired-feed article can also carry a
    retained-feed relevance link. Such articles are never deleted.
    """

    return (
        sa.select(sa.literal(1))
        .select_from(SymbolNewsRelevance)
        .where(
            SymbolNewsRelevance.article_id == NewsArticle.id,
            SymbolNewsRelevance.feed_source.in_(NEWS_KEPT_FEEDS),
        )
        .correlate(NewsArticle)
        .exists()
    )


def _news_step(
    session_factory: async_sessionmaker[AsyncSession],
    feeds: Sequence[str],
    scope: PruneScope,
) -> StepFn:
    async def step(after: int, size: int) -> StepResult:
        async with session_factory() as session, session.begin():
            ids = list(
                (
                    await session.execute(
                        select(NewsArticle.id)
                        .where(
                            NewsArticle.feed_source.in_(feeds),
                            NewsArticle.id > after,
                            ~_retained_link_exists(),
                            *_news_scope(scope),
                        )
                        .order_by(NewsArticle.id)
                        .limit(size)
                    )
                ).scalars()
            )
            if not ids:
                return StepResult(selected=0, deleted=0, last_id=None)
            candidate_last = ids[-1]
            # Lock the candidate parents, then re-check the retained-link predicate
            # under the locks (review r4). A retained-feed insert that references one of
            # these rows either committed before the lock (seen by the re-check) or waits
            # for this transaction and then fails its foreign key. The unlocked candidate
            # query alone left a window between the check and the cascade.
            locked = list(
                (
                    await session.execute(
                        select(NewsArticle.id)
                        .where(NewsArticle.id.in_(ids))
                        .order_by(NewsArticle.id)
                        .with_for_update()
                    )
                ).scalars()
            )
            ids = list(
                (
                    await session.execute(
                        select(NewsArticle.id)
                        .where(
                            NewsArticle.id.in_(locked),
                            NewsArticle.feed_source.in_(feeds),
                            ~_retained_link_exists(),
                            *_news_scope(scope),
                        )
                        .order_by(NewsArticle.id)
                    )
                ).scalars()
            )
            if not ids:
                # Every candidate gained a retained link; skip the batch, advance the cursor.
                return StepResult(selected=0, deleted=0, last_id=candidate_last)
            deleted, dependents = await _delete_articles_and_dependents(session, ids)
            return StepResult(
                selected=len(ids),
                deleted=deleted,
                last_id=candidate_last,
                dependents=dependents,
            )

    return step


async def _delete_articles_and_dependents(
    session: AsyncSession, ids: Sequence[int]
) -> tuple[int, dict[str, int]]:
    """Delete the dependents, then the articles, inside the caller's transaction."""

    relevance = await session.execute(
        delete(SymbolNewsRelevance).where(SymbolNewsRelevance.article_id.in_(ids))
    )
    related = await session.execute(
        delete(NewsArticleRelatedSymbol).where(
            NewsArticleRelatedSymbol.article_id.in_(ids)
        )
    )
    analysis = await session.execute(
        delete(NewsAnalysisResult).where(NewsAnalysisResult.article_id.in_(ids))
    )
    articles = await session.execute(delete(NewsArticle).where(NewsArticle.id.in_(ids)))
    deleted = articles.rowcount or 0
    _require_all_deleted(len(ids), deleted)
    return deleted, {
        "symbol_news_relevance": relevance.rowcount or 0,
        "news_article_related_symbols": related.rowcount or 0,
        "news_analysis_results": analysis.rowcount or 0,
    }


def _effective_seen_at() -> sa.ColumnElement[Any]:
    """First-received time; ``created_at`` read as UTC when that is NULL (hk 8672).

    Writers store ``created_at`` as naive UTC, so the fallback reads it in UTC.
    """

    return func.coalesce(
        NewsArticle.first_received_at,
        func.timezone("UTC", NewsArticle.created_at),
    )


def _retention_expired(cutoffs: RetentionCutoffs) -> sa.ColumnElement[bool]:
    seen = _effective_seen_at()
    return sa.or_(
        sa.and_(NewsArticle.feed_source == MAINNEWS_FEED, seen < cutoffs.mainnews),
        sa.and_(
            NewsArticle.feed_source.is_distinct_from(MAINNEWS_FEED),
            seen < cutoffs.general,
        ),
    )


def _judged_link_exists() -> sa.ColumnElement[bool]:
    """True for an article with a confirmed or excluded relevance link (hk 8672)."""

    return (
        sa.select(sa.literal(1))
        .select_from(SymbolNewsRelevance)
        .where(
            SymbolNewsRelevance.article_id == NewsArticle.id,
            SymbolNewsRelevance.status.in_(PROTECTED_RELEVANCE_STATUSES),
        )
        .correlate(NewsArticle)
        .exists()
    )


def _retention_news_step(
    session_factory: async_sessionmaker[AsyncSession],
    cutoffs: RetentionCutoffs,
    scope: PruneScope,
) -> StepFn:
    """Expired, unjudged articles, locked and re-checked like the feed step."""

    async def step(after: int, size: int) -> StepResult:
        async with session_factory() as session, session.begin():
            ids = list(
                (
                    await session.execute(
                        select(NewsArticle.id)
                        .where(
                            NewsArticle.id > after,
                            _retention_expired(cutoffs),
                            ~_judged_link_exists(),
                            *_news_scope(scope),
                        )
                        .order_by(NewsArticle.id)
                        .limit(size)
                    )
                ).scalars()
            )
            if not ids:
                return StepResult(selected=0, deleted=0, last_id=None)
            candidate_last = ids[-1]
            # Same locking order as the feed step: lock the candidates, then re-check
            # the judged-link predicate under the locks (a confirmed or excluded link
            # committed before the lock is seen; one that waits fails its foreign key).
            locked = list(
                (
                    await session.execute(
                        select(NewsArticle.id)
                        .where(NewsArticle.id.in_(ids))
                        .order_by(NewsArticle.id)
                        .with_for_update()
                    )
                ).scalars()
            )
            ids = list(
                (
                    await session.execute(
                        select(NewsArticle.id)
                        .where(
                            NewsArticle.id.in_(locked),
                            _retention_expired(cutoffs),
                            ~_judged_link_exists(),
                            *_news_scope(scope),
                        )
                        .order_by(NewsArticle.id)
                    )
                ).scalars()
            )
            if not ids:
                return StepResult(selected=0, deleted=0, last_id=candidate_last)
            deleted, dependents = await _delete_articles_and_dependents(session, ids)
            return StepResult(
                selected=len(ids),
                deleted=deleted,
                last_id=candidate_last,
                dependents=dependents,
            )

    return step


def _ingestion_scope(scope: PruneScope) -> list[sa.ColumnElement[bool]]:
    return [NewsIngestionRun.run_uuid.contains(scope.marker)] if scope.marker else []


def _newest_run_ids() -> sa.Select[tuple[int]]:
    """The newest ingestion run id of every market; these rows are always kept."""

    return (
        sa.select(func.max(NewsIngestionRun.id))
        .group_by(NewsIngestionRun.market)
        .correlate(None)
    )


def _retention_runs_step(
    session_factory: async_sessionmaker[AsyncSession],
    cutoffs: RetentionCutoffs,
    scope: PruneScope,
) -> StepFn:
    async def step(after: int, size: int) -> StepResult:
        async with session_factory() as session, session.begin():
            ids = list(
                (
                    await session.execute(
                        select(NewsIngestionRun.id)
                        .where(
                            NewsIngestionRun.id > after,
                            func.timezone("UTC", NewsIngestionRun.created_at)
                            < cutoffs.general,
                            NewsIngestionRun.id.not_in(_newest_run_ids()),
                            *_ingestion_scope(scope),
                        )
                        .order_by(NewsIngestionRun.id)
                        .limit(size)
                    )
                ).scalars()
            )
            if not ids:
                return StepResult(selected=0, deleted=0, last_id=None)
            runs = await session.execute(
                delete(NewsIngestionRun).where(NewsIngestionRun.id.in_(ids))
            )
            deleted = runs.rowcount or 0
            _require_all_deleted(len(ids), deleted)
            return StepResult(selected=len(ids), deleted=deleted, last_id=ids[-1])

    return step


def _market_event_step(
    session_factory: async_sessionmaker[AsyncSession],
    triple: tuple[str, str, str],
    scope: PruneScope,
) -> StepFn:
    source, category, market = triple

    async def step(after: int, size: int) -> StepResult:
        async with session_factory() as session, session.begin():
            ids = list(
                (
                    await session.execute(
                        select(MarketEvent.id)
                        .where(
                            MarketEvent.source == source,
                            MarketEvent.category == category,
                            MarketEvent.market == market,
                            MarketEvent.id > after,
                            *_market_event_scope(scope),
                        )
                        .order_by(MarketEvent.id)
                        .limit(size)
                    )
                ).scalars()
            )
            if not ids:
                return StepResult(selected=0, deleted=0, last_id=None)
            values = await session.execute(
                delete(MarketEventValue).where(MarketEventValue.event_id.in_(ids))
            )
            events = await session.execute(
                delete(MarketEvent).where(MarketEvent.id.in_(ids))
            )
            deleted = events.rowcount or 0
            _require_all_deleted(len(ids), deleted)
            return StepResult(
                selected=len(ids),
                deleted=deleted,
                last_id=ids[-1],
                dependents={"market_event_values": values.rowcount or 0},
            )

    return step


def _partition_step(
    session_factory: async_sessionmaker[AsyncSession],
    triple: tuple[str, str, str],
    scope: PruneScope,
) -> StepFn:
    source, category, market = triple

    async def step(after: int, size: int) -> StepResult:
        async with session_factory() as session, session.begin():
            ids = list(
                (
                    await session.execute(
                        select(MarketEventIngestionPartition.id)
                        .where(
                            MarketEventIngestionPartition.source == source,
                            MarketEventIngestionPartition.category == category,
                            MarketEventIngestionPartition.market == market,
                            MarketEventIngestionPartition.id > after,
                            *_partition_scope(scope),
                        )
                        .order_by(MarketEventIngestionPartition.id)
                        .limit(size)
                    )
                ).scalars()
            )
            if not ids:
                return StepResult(selected=0, deleted=0, last_id=None)
            parts = await session.execute(
                delete(MarketEventIngestionPartition).where(
                    MarketEventIngestionPartition.id.in_(ids)
                )
            )
            deleted = parts.rowcount or 0
            _require_all_deleted(len(ids), deleted)
            return StepResult(selected=len(ids), deleted=deleted, last_id=ids[-1])

    return step


def _toss_valuation_step(
    session_factory: async_sessionmaker[AsyncSession], scope: PruneScope
) -> StepFn:
    async def step(after: int, size: int) -> StepResult:
        async with session_factory() as session, session.begin():
            ids = list(
                (
                    await session.execute(
                        select(MarketValuationSnapshot.id)
                        .where(
                            MarketValuationSnapshot.source == TOSS_VALUATION_SOURCE,
                            MarketValuationSnapshot.id > after,
                            superseded_by_newer_row(TOSS_VALUATION_SOURCE),
                            *_toss_scope(scope),
                        )
                        .order_by(MarketValuationSnapshot.id)
                        .limit(size)
                    )
                ).scalars()
            )
            if not ids:
                return StepResult(selected=0, deleted=0, last_id=None)
            rows = await session.execute(
                delete(MarketValuationSnapshot).where(
                    MarketValuationSnapshot.id.in_(ids)
                )
            )
            deleted = rows.rowcount or 0
            _require_all_deleted(len(ids), deleted)
            return StepResult(selected=len(ids), deleted=deleted, last_id=ids[-1])

    return step


# ---------------------------------------------------------------------------
# Preview (SELECT only)
# ---------------------------------------------------------------------------


async def _scalar(session: AsyncSession, stmt: Any) -> int:
    return int((await session.execute(stmt)).scalar_one() or 0)


async def _news_preview(
    session: AsyncSession, feeds: Sequence[str], all_retired: Sequence[str]
) -> dict[str, Any]:
    by_feed: dict[str, dict[str, int]] = {
        feed: {
            "articles": 0,
            "protected_by_retained_feed_link": 0,
            "symbol_news_relevance": 0,
            "news_article_related_symbols": 0,
            "news_analysis_results": 0,
        }
        for feed in all_retired
    }
    article_rows = await session.execute(
        select(NewsArticle.feed_source, func.count(NewsArticle.id))
        .where(NewsArticle.feed_source.in_(all_retired))
        .group_by(NewsArticle.feed_source)
    )
    for feed, count in article_rows.all():
        by_feed[feed]["articles"] = int(count)
    protected_rows = await session.execute(
        select(NewsArticle.feed_source, func.count(NewsArticle.id))
        .where(NewsArticle.feed_source.in_(all_retired), _retained_link_exists())
        .group_by(NewsArticle.feed_source)
    )
    for feed, count in protected_rows.all():
        by_feed[feed]["protected_by_retained_feed_link"] = int(count)
    for label, model in (
        ("symbol_news_relevance", SymbolNewsRelevance),
        ("news_article_related_symbols", NewsArticleRelatedSymbol),
        ("news_analysis_results", NewsAnalysisResult),
    ):
        rows = await session.execute(
            select(NewsArticle.feed_source, func.count(model.id))
            .join(model, model.article_id == NewsArticle.id)
            .where(
                NewsArticle.feed_source.in_(all_retired),
                ~_retained_link_exists(),
            )
            .group_by(NewsArticle.feed_source)
        )
        for feed, count in rows.all():
            by_feed[feed][label] = int(count)
    for feed in all_retired:
        by_feed[feed]["deletable_articles"] = (
            by_feed[feed]["articles"] - by_feed[feed]["protected_by_retained_feed_link"]
        )
    selected_articles = sum(by_feed[feed]["deletable_articles"] for feed in feeds)
    return {
        "matched": selected_articles,
        "by_feed": by_feed,
        "selected_feeds": list(feeds),
    }


async def _retention_news_preview(
    session: AsyncSession, cutoffs: RetentionCutoffs
) -> dict[str, Any]:
    expired = _retention_expired(cutoffs)
    judged = _judged_link_exists()
    matched_rows = await session.execute(
        select(NewsArticle.feed_source, func.count(NewsArticle.id))
        .where(expired)
        .group_by(NewsArticle.feed_source)
    )
    protected_rows = await session.execute(
        select(NewsArticle.feed_source, func.count(NewsArticle.id))
        .where(expired, judged)
        .group_by(NewsArticle.feed_source)
    )
    matched = {feed or "(null)": int(n) for feed, n in matched_rows.all()}
    protected = {feed or "(null)": int(n) for feed, n in protected_rows.all()}
    by_feed = {
        feed: {
            "expired": matched[feed],
            "protected_judged": protected.get(feed, 0),
            "deletable": matched[feed] - protected.get(feed, 0),
        }
        for feed in sorted(matched)
    }
    deletable_ids = select(NewsArticle.id).where(expired, ~judged).subquery()
    dependents: dict[str, int] = {}
    for label, model in (
        ("symbol_news_relevance", SymbolNewsRelevance),
        ("news_article_related_symbols", NewsArticleRelatedSymbol),
        ("news_analysis_results", NewsAnalysisResult),
    ):
        dependents[label] = await _scalar(
            session,
            select(func.count(model.id)).where(
                model.article_id.in_(select(deletable_ids.c.id))
            ),
        )
    return {
        "deletable": sum(entry["deletable"] for entry in by_feed.values()),
        "protected_judged": sum(
            entry["protected_judged"] for entry in by_feed.values()
        ),
        "by_feed": by_feed,
        "dependents": dependents,
    }


async def _retention_runs_preview(
    session: AsyncSession, cutoffs: RetentionCutoffs
) -> dict[str, Any]:
    total = await _scalar(session, select(func.count(NewsIngestionRun.id)))
    kept_newest = await _scalar(
        session,
        select(func.count()).select_from(_newest_run_ids().subquery()),
    )
    expired = await _scalar(
        session,
        select(func.count(NewsIngestionRun.id)).where(
            func.timezone("UTC", NewsIngestionRun.created_at) < cutoffs.general,
            NewsIngestionRun.id.not_in(_newest_run_ids()),
        ),
    )
    return {
        "rows_total": total,
        "markets_kept_newest": kept_newest,
        "deletable": expired,
    }


async def _market_events_preview(session: AsyncSession) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for source, category, market in MARKET_EVENT_RETIRED_TRIPLES:
        key = f"{source}/{category}/{market}"
        events = await _scalar(
            session,
            select(func.count(MarketEvent.id)).where(
                MarketEvent.source == source,
                MarketEvent.category == category,
                MarketEvent.market == market,
            ),
        )
        values = await _scalar(
            session,
            select(func.count(MarketEventValue.id))
            .join(MarketEvent, MarketEvent.id == MarketEventValue.event_id)
            .where(
                MarketEvent.source == source,
                MarketEvent.category == category,
                MarketEvent.market == market,
            ),
        )
        partitions = await _scalar(
            session,
            select(func.count(MarketEventIngestionPartition.id)).where(
                MarketEventIngestionPartition.source == source,
                MarketEventIngestionPartition.category == category,
                MarketEventIngestionPartition.market == market,
            ),
        )
        out[key] = {
            "matched": events,
            "market_event_values": values,
            "market_event_ingestion_partitions": partitions,
        }
    return out


async def _toss_valuation_preview(session: AsyncSession) -> dict[str, Any]:
    total = await _scalar(
        session,
        select(func.count(MarketValuationSnapshot.id)).where(
            MarketValuationSnapshot.source == TOSS_VALUATION_SOURCE
        ),
    )
    superseded = await _scalar(
        session,
        select(func.count(MarketValuationSnapshot.id)).where(
            MarketValuationSnapshot.source == TOSS_VALUATION_SOURCE,
            superseded_by_newer_row(TOSS_VALUATION_SOURCE),
        ),
    )
    return {"matched": superseded, "toss_rows_total": total}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _selected_categories(only: Sequence[str] | None) -> tuple[str, ...]:
    if not only:
        return ALL_CATEGORIES
    unknown = set(only) - set(ALL_CATEGORIES)
    if unknown:
        raise PruneInputError(f"unknown --only category: {sorted(unknown)}")
    return tuple(c for c in ALL_CATEGORIES if c in set(only))


async def run_preview(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    only: Sequence[str] | None = None,
) -> dict[str, Any]:
    categories = _selected_categories(only)
    feeds = news_feeds_to_delete()
    report: dict[str, Any] = {"mode": "preview", "categories": {}}
    async with session_factory() as session:
        if CATEGORY_NEWS in categories:
            report["categories"][CATEGORY_NEWS] = await _news_preview(
                session, feeds, NEWS_RETIRED_FEEDS
            )
        if CATEGORY_MARKET_EVENTS in categories:
            report["categories"][CATEGORY_MARKET_EVENTS] = await _market_events_preview(
                session
            )
        if CATEGORY_TOSS_VALUATION in categories:
            report["categories"][
                CATEGORY_TOSS_VALUATION
            ] = await _toss_valuation_preview(session)
    return report


async def run_commit(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    batch_size: int,
    only: Sequence[str] | None = None,
    scope: PruneScope = PruneScope(),
) -> dict[str, Any]:
    categories = _selected_categories(only)
    feeds = news_feeds_to_delete()
    report: dict[str, Any] = {
        "mode": "commit",
        "batch_size": batch_size,
        "categories": {},
    }
    if CATEGORY_NEWS in categories:
        deleted, dependents, batches = await run_batches(
            _news_step(session_factory, feeds, scope), batch_size
        )
        report["categories"][CATEGORY_NEWS] = {
            "articles_deleted": deleted,
            "dependents_deleted": dependents,
            "batches": batches,
            "selected_feeds": list(feeds),
        }
    if CATEGORY_MARKET_EVENTS in categories:
        events_report: dict[str, Any] = {}
        for triple in MARKET_EVENT_RETIRED_TRIPLES:
            key = "/".join(triple)
            events_deleted, dependents, batches = await run_batches(
                _market_event_step(session_factory, triple, scope), batch_size
            )
            parts_deleted, _, parts_batches = await run_batches(
                _partition_step(session_factory, triple, scope), batch_size
            )
            events_report[key] = {
                "events_deleted": events_deleted,
                "dependents_deleted": dependents,
                "batches": batches,
                "partitions_deleted": parts_deleted,
                "partition_batches": parts_batches,
            }
        report["categories"][CATEGORY_MARKET_EVENTS] = events_report
    if CATEGORY_TOSS_VALUATION in categories:
        deleted, _, batches = await run_batches(
            _toss_valuation_step(session_factory, scope), batch_size
        )
        report["categories"][CATEGORY_TOSS_VALUATION] = {
            "toss_rows_deleted": deleted,
            "batches": batches,
        }
    return report


async def run_retention_preview(
    session_factory: async_sessionmaker[AsyncSession], *, now: datetime
) -> dict[str, Any]:
    """Counts the ``--retention`` commit would delete. Writes nothing."""

    cutoffs = retention_cutoffs(now)
    report: dict[str, Any] = {
        "mode": "preview",
        "retention": True,
        "cutoffs": cutoffs.as_report(),
        "categories": {},
    }
    async with session_factory() as session:
        report["categories"][CATEGORY_NEWS_RETENTION] = await _retention_news_preview(
            session, cutoffs
        )
        report["categories"][
            CATEGORY_NEWS_INGESTION_RUNS
        ] = await _retention_runs_preview(session, cutoffs)
    return report


async def run_retention_commit(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    batch_size: int,
    scope: PruneScope = PruneScope(),
) -> dict[str, Any]:
    """Delete expired articles and runs in bounded batches. Re-running deletes nothing."""

    cutoffs = retention_cutoffs(now)
    articles_deleted, dependents, article_batches = await run_batches(
        _retention_news_step(session_factory, cutoffs, scope), batch_size
    )
    runs_deleted, _, run_batches_count = await run_batches(
        _retention_runs_step(session_factory, cutoffs, scope), batch_size
    )
    return {
        "mode": "commit",
        "retention": True,
        "batch_size": batch_size,
        "cutoffs": cutoffs.as_report(),
        "categories": {
            CATEGORY_NEWS_RETENTION: {
                "articles_deleted": articles_deleted,
                "dependents_deleted": dependents,
                "batches": article_batches,
            },
            CATEGORY_NEWS_INGESTION_RUNS: {
                "runs_deleted": runs_deleted,
                "batches": run_batches_count,
            },
        },
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _database_url(env_name: str) -> str:
    """Resolve the named URL; a plain ``postgresql://`` DSN is normalized to asyncpg.

    Errors never echo the URL.
    """

    if not _ENV_NAME.fullmatch(env_name):
        raise PruneInputError(
            "--database-url-env must be an environment variable name "
            "(letters, digits, underscore; not starting with a digit)"
        )
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        raise PruneInputError(f"environment variable {env_name} is not set or empty")
    not_postgres = PruneInputError(
        f"environment variable {env_name} does not hold a complete PostgreSQL URL"
    )
    try:
        url = make_url(raw.strip())
    except Exception:
        raise not_postgres from None
    if url.drivername not in ("postgresql", "postgresql+asyncpg") or not url.database:
        raise not_postgres
    url = url.set(drivername="postgresql+asyncpg")
    return url.render_as_string(hide_password=False)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Prune retired non-price history (news feeds, retired market-event "
            "triples, superseded Toss market-cap rows), or apply the news retention "
            "window with --retention. Preview unless --commit."
        )
    )
    parser.add_argument(
        "--database-url-env",
        required=True,
        metavar="NAME",
        help="Name of the one environment variable that holds the PostgreSQL URL",
    )
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Delete in bounded batches; without it only counts are printed",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Rows per transaction (1..{MAX_BATCH_SIZE}, default {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument(
        "--only",
        action="append",
        choices=ALL_CATEGORIES,
        help="Restrict to one category (repeatable); not valid with --retention",
    )
    parser.add_argument(
        "--retention",
        action="store_true",
        help=(
            "Run the news retention window instead (articles older than "
            f"{RETENTION_DAYS} days; mainnews {MAINNEWS_RETENTION_DAYS} days; "
            "judged articles kept; newest ingestion run per market kept)"
        ),
    )
    return parser


async def _main_async(args: argparse.Namespace) -> int:
    try:
        size = batch_size_or_raise(args.batch_size)
        url = _database_url(args.database_url_env)
        if args.retention and args.only:
            raise PruneInputError("--only cannot be combined with --retention")
    except PruneInputError as exc:
        print(json.dumps({"status": "input_error", "error": str(exc)}), file=sys.stderr)
        return EXIT_ERROR

    try:
        engine = create_async_engine(url, pool_pre_ping=True)
    except Exception as exc:  # driver or URL problems; never echo the URL
        print(
            json.dumps({"status": "error", "error_class": type(exc).__name__}),
            file=sys.stderr,
        )
        return EXIT_ERROR
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    try:
        if args.retention and args.commit:
            report = await run_retention_commit(
                session_factory, now=now, batch_size=size
            )
        elif args.retention:
            report = await run_retention_preview(session_factory, now=now)
        elif args.commit:
            report = await run_commit(
                session_factory,
                batch_size=size,
                only=args.only,
            )
        else:
            report = await run_preview(session_factory, only=args.only)
    except PruneInputError as exc:
        print(json.dumps({"status": "input_error", "error": str(exc)}), file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:  # database or invariant failure; never echo the URL
        print(
            json.dumps({"status": "error", "error_class": type(exc).__name__}),
            file=sys.stderr,
        )
        return EXIT_ERROR
    finally:
        await engine.dispose()

    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
