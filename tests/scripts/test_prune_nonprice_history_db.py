"""DB proof for scripts/prune_nonprice_history.py (hk 5751, CI only).

``--commit`` deletes exactly the targeted rows and their dependents, keeps the
kept-list rows and the latest Toss row per symbol, works in batches of one
row, and a second run is a no-op.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from app.core.db import AsyncSessionLocal, engine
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
from scripts import prune_nonprice_history as prune
from tests._run_owned_database import validate_run_owned_database_url

validate_run_owned_database_url(engine.url)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

RETIRED_FEED = "rss_cnbc_finance"
KEPT_FEED = "naver_item_news"
NOW = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)  # timestamptz columns (MarketEvent)
NOW_NAIVE = datetime(2026, 11, 20, 0, 0)  # timestamp-without-time-zone columns
MARK = uuid.uuid4().hex[:8].upper()  # tags this run's urls, event ids and symbols
# A partition date no other fixture uses; partitions carry no marker of their own.
PARTITION_DATE = date(2100, 1, 1) + timedelta(days=int(MARK, 16) % 3000)
SCOPE = prune.PruneScope(marker=MARK, partition_dates=frozenset({PARTITION_DATE}))


async def _seed(session) -> dict[str, object]:
    def article(feed: str, tag: str) -> NewsArticle:
        return NewsArticle(
            url=f"https://example.invalid/prune/{MARK}/{tag}",
            title=f"prune {tag}",
            market="kr",
            feed_source=feed,
            scraped_at=NOW_NAIVE,
            created_at=NOW_NAIVE,
        )

    retired_a = article(RETIRED_FEED, "retired-a")
    retired_b = article(RETIRED_FEED, "retired-b")
    shared = article(RETIRED_FEED, "shared")  # first seen on a retired feed
    kept = article(KEPT_FEED, "kept")
    session.add_all([retired_a, retired_b, shared, kept])
    await session.flush()

    symbol = f"P{MARK}"
    for art in (retired_a, shared, kept):
        session.add(
            SymbolNewsRelevance(
                article_id=art.id,
                market="kr",
                symbol=symbol,
                feed_source=KEPT_FEED if art is shared else art.feed_source,
                first_seen_at=NOW_NAIVE,
                status="pending",
                created_at=NOW_NAIVE,
                updated_at=NOW_NAIVE,
            )
        )
    session.add(
        NewsArticleRelatedSymbol(
            article_id=retired_a.id,
            market="kr",
            symbol=symbol,
            source="fixture",
            relation_type="direct",
            relation_evidence={"kind": "test_fixture", "source": "fixture"},
            created_at=NOW_NAIVE,
        )
    )
    session.add(
        NewsAnalysisResult(
            article_id=retired_a.id,
            model_name="fixture",
            sentiment="neutral",
            summary="fixture",
            key_points=[],
            confidence=50,
            prompt="fixture",
            raw_response="fixture",
            created_at=NOW_NAIVE,
        )
    )

    tv_event = MarketEvent(
        category="economic",
        market="global",
        event_date=date(2026, 6, 1),
        source="tradingview",
        source_event_id=f"tv-{MARK}",
        created_at=NOW,
    )
    dart_event = MarketEvent(
        category="disclosure",
        market="kr",
        event_date=date(2026, 6, 1),
        source="dart",
        source_event_id=f"dart-{MARK}",
        created_at=NOW,
    )
    session.add_all([tv_event, dart_event])
    await session.flush()
    session.add(MarketEventValue(event_id=tv_event.id, metric_name="cpi"))
    session.add(
        MarketEventIngestionPartition(
            source="tradingview",
            category="economic",
            market="global",
            partition_date=PARTITION_DATE,
        )
    )
    session.add(
        MarketEventIngestionPartition(
            source="dart",
            category="disclosure",
            market="kr",
            partition_date=PARTITION_DATE,
        )
    )

    toss_symbol = f"T{MARK}"
    single_symbol = f"S{MARK}"
    for offset in range(3):
        session.add(
            MarketValuationSnapshot(
                market="kr",
                symbol=toss_symbol,
                snapshot_date=date(2026, 6, 1) + timedelta(days=offset),
                source="toss_openapi",
                market_cap=1000 + offset,
            )
        )
    session.add(
        MarketValuationSnapshot(
            market="kr",
            symbol=single_symbol,
            snapshot_date=date(2026, 6, 1),
            source="toss_openapi",
            market_cap=5,
        )
    )
    session.add(
        MarketValuationSnapshot(
            market="kr",
            symbol=toss_symbol,
            snapshot_date=date(2026, 6, 1),
            source="naver_finance",
            per=7,
            pbr=1,
        )
    )
    await session.commit()
    return {
        "retired_a": retired_a.id,
        "retired_b": retired_b.id,
        "shared": shared.id,
        "kept": kept.id,
        "tv_event": tv_event.id,
        "dart_event": dart_event.id,
        "toss_symbol": toss_symbol,
        "single_symbol": single_symbol,
    }


async def _cleanup(session) -> None:
    await session.execute(
        delete(NewsArticle).where(
            NewsArticle.url.like(f"https://example.invalid/prune/{MARK}/%")
        )
    )
    await session.execute(
        delete(MarketEvent).where(
            MarketEvent.source_event_id.in_([f"tv-{MARK}", f"dart-{MARK}"])
        )
    )
    await session.execute(
        delete(MarketEventIngestionPartition).where(
            MarketEventIngestionPartition.partition_date == PARTITION_DATE,
            MarketEventIngestionPartition.source.in_(["tradingview", "dart"]),
        )
    )
    await session.execute(
        delete(MarketValuationSnapshot).where(
            MarketValuationSnapshot.symbol.in_([f"T{MARK}", f"S{MARK}"])
        )
    )
    await session.commit()


async def _ids(session, model, column_ids):
    return set(
        (
            await session.execute(select(model.id).where(model.id.in_(column_ids)))
        ).scalars()
    )


@pytest_asyncio.fixture
async def seeded():
    async with AsyncSessionLocal() as session:
        ids = await _seed(session)
    try:
        yield ids
    finally:
        async with AsyncSessionLocal() as session:
            await _cleanup(session)


async def test_preview_counts_our_rows_and_writes_nothing(seeded) -> None:
    report = await prune.run_preview(AsyncSessionLocal)
    news = report["categories"]["news"]
    assert news["by_feed"][RETIRED_FEED]["protected_by_retained_feed_link"] >= 1
    assert news["by_feed"][RETIRED_FEED]["articles"] >= 3
    assert news["by_feed"][RETIRED_FEED]["symbol_news_relevance"] >= 1
    assert news["by_feed"][RETIRED_FEED]["news_article_related_symbols"] >= 1
    assert news["by_feed"][RETIRED_FEED]["news_analysis_results"] >= 1
    assert report["categories"]["toss_valuation"]["matched"] >= 2

    async with AsyncSessionLocal() as session:
        assert seeded["retired_a"] in await _ids(
            session, NewsArticle, [seeded["retired_a"]]
        )


async def test_commit_deletes_exactly_the_targets_and_dependents_in_one_row_batches(
    seeded,
) -> None:
    report = await prune.run_commit(AsyncSessionLocal, batch_size=1, scope=SCOPE)
    assert report["mode"] == "commit"
    assert "held_news_feeds_kept" not in report

    # Exact counts for this run's fixture rows only (the scope excludes other rows).
    news = report["categories"]["news"]
    assert news["articles_deleted"] == 2  # retired_a and retired_b; shared is protected
    assert news["dependents_deleted"] == {
        "symbol_news_relevance": 1,
        "news_article_related_symbols": 1,
        "news_analysis_results": 1,
    }
    tv = report["categories"]["market_events"]["tradingview/economic/global"]
    assert tv["events_deleted"] == 1
    assert tv["dependents_deleted"] == {"market_event_values": 1}
    assert tv["partitions_deleted"] == 1
    assert (
        report["categories"]["market_events"]["wisefn/earnings/kr"]["events_deleted"]
        == 0
    )
    assert report["categories"]["toss_valuation"]["toss_rows_deleted"] == 2

    async with AsyncSessionLocal() as session:
        # Retired article rows and every dependent of them are gone.
        assert (
            await _ids(session, NewsArticle, [seeded["retired_a"], seeded["retired_b"]])
            == set()
        )
        assert (
            await session.execute(
                select(SymbolNewsRelevance.id).where(
                    SymbolNewsRelevance.article_id == seeded["retired_a"]
                )
            )
        ).first() is None
        assert (
            await session.execute(
                select(NewsArticleRelatedSymbol.id).where(
                    NewsArticleRelatedSymbol.article_id == seeded["retired_a"]
                )
            )
        ).first() is None
        assert (
            await session.execute(
                select(NewsAnalysisResult.id).where(
                    NewsAnalysisResult.article_id == seeded["retired_a"]
                )
            )
        ).first() is None

        # An article a retained feed also links is protected and survives.
        assert await _ids(session, NewsArticle, [seeded["shared"]]) == {
            seeded["shared"]
        }

        # Kept feed and its relevance row survive.
        assert await _ids(session, NewsArticle, [seeded["kept"]]) == {seeded["kept"]}
        assert (
            await session.execute(
                select(SymbolNewsRelevance.id).where(
                    SymbolNewsRelevance.article_id == seeded["kept"]
                )
            )
        ).first() is not None

        # Retired market-event triple gone with its values and partition; DART kept.
        assert await _ids(session, MarketEvent, [seeded["tv_event"]]) == set()
        assert await _ids(session, MarketEvent, [seeded["dart_event"]]) == {
            seeded["dart_event"]
        }
        assert (
            await session.execute(
                select(MarketEventValue.id).where(
                    MarketEventValue.event_id == seeded["tv_event"]
                )
            )
        ).first() is None
        assert (
            await session.execute(
                select(MarketEventIngestionPartition.id).where(
                    MarketEventIngestionPartition.source == "tradingview",
                    MarketEventIngestionPartition.partition_date == PARTITION_DATE,
                )
            )
        ).first() is None
        assert (
            await session.execute(
                select(MarketEventIngestionPartition.id).where(
                    MarketEventIngestionPartition.source == "dart",
                    MarketEventIngestionPartition.partition_date == PARTITION_DATE,
                )
            )
        ).first() is not None

        # Toss: only the latest row per symbol remains; other source untouched.
        toss_rows = (
            await session.execute(
                select(
                    MarketValuationSnapshot.snapshot_date,
                    MarketValuationSnapshot.source,
                ).where(
                    MarketValuationSnapshot.symbol == seeded["toss_symbol"],
                    MarketValuationSnapshot.market == "kr",
                )
            )
        ).all()
        assert sorted((row.source, row.snapshot_date) for row in toss_rows) == [
            ("naver_finance", date(2026, 6, 1)),
            ("toss_openapi", date(2026, 6, 3)),
        ]
        single = (
            (
                await session.execute(
                    select(MarketValuationSnapshot.snapshot_date).where(
                        MarketValuationSnapshot.symbol == seeded["single_symbol"],
                        MarketValuationSnapshot.market == "kr",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert single == [date(2026, 6, 1)]


async def test_second_commit_is_a_no_op(seeded) -> None:
    await prune.run_commit(AsyncSessionLocal, batch_size=1, scope=SCOPE)
    second = await prune.run_commit(AsyncSessionLocal, batch_size=1, scope=SCOPE)
    assert second["categories"]["news"]["articles_deleted"] == 0
    assert second["categories"]["news"]["batches"] == 0
    assert second["categories"]["toss_valuation"]["toss_rows_deleted"] == 0
    for triple_report in second["categories"]["market_events"].values():
        assert triple_report["events_deleted"] == 0
        assert triple_report["partitions_deleted"] == 0


async def test_failed_batch_rolls_back_while_the_earlier_batch_stays_committed(
    seeded,
) -> None:
    """Batch 1 (retired_a) commits. Batch 2 (retired_b) gets a dependent delete
    run first, then a test-local trigger refuses its parent delete. Batch 2 must
    roll back entirely: retired_b and its dependent remain, and retired_a stays gone."""

    trigger = f"pytest_prune_block_{MARK.lower()}"
    later_id = int(seeded["retired_b"])
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                f"CREATE OR REPLACE FUNCTION {trigger}() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN "
                f"IF OLD.id = {later_id} THEN RAISE EXCEPTION 'prune rollback probe'; END IF; "
                "RETURN OLD; END $$"
            )
        )
        await session.execute(
            text(
                f"CREATE TRIGGER {trigger} BEFORE DELETE ON news_articles "
                f"FOR EACH ROW EXECUTE FUNCTION {trigger}()"
            )
        )
        session.add(
            SymbolNewsRelevance(
                article_id=later_id,
                market="kr",
                symbol=f"P{MARK}",
                feed_source=RETIRED_FEED,
                first_seen_at=NOW_NAIVE,
                status="pending",
                created_at=NOW_NAIVE,
                updated_at=NOW_NAIVE,
            )
        )
        await session.commit()
    try:
        with pytest.raises(DBAPIError):
            await prune.run_commit(
                AsyncSessionLocal, batch_size=1, only=["news"], scope=SCOPE
            )

        async with AsyncSessionLocal() as session:  # fresh session reads what persisted
            assert await _ids(session, NewsArticle, [seeded["retired_a"]]) == set()
            assert (
                await session.execute(
                    select(SymbolNewsRelevance.id).where(
                        SymbolNewsRelevance.article_id == seeded["retired_a"]
                    )
                )
            ).first() is None
            assert await _ids(session, NewsArticle, [later_id]) == {later_id}
            assert (
                await session.execute(
                    select(SymbolNewsRelevance.id).where(
                        SymbolNewsRelevance.article_id == later_id
                    )
                )
            ).first() is not None
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(
                text(f"DROP TRIGGER IF EXISTS {trigger} ON news_articles")
            )
            await session.execute(text(f"DROP FUNCTION IF EXISTS {trigger}()"))
            await session.commit()


async def test_retained_link_committed_during_the_prune_is_kept(seeded) -> None:
    """Review r4: a retained-feed link for retired_b that commits after the candidate
    query but before the parent delete must protect retired_b. A holder session
    inserts that link uncommitted; the prune waits on the candidate lock; the holder
    commits; the re-check under the lock keeps retired_b and its link."""

    later_id = int(seeded["retired_b"])
    async with AsyncSessionLocal() as holder:
        holder.add(
            SymbolNewsRelevance(
                article_id=later_id,
                market="kr",
                symbol=f"P{MARK}",
                feed_source=KEPT_FEED,
                first_seen_at=NOW_NAIVE,
                status="pending",
                created_at=NOW_NAIVE,
                updated_at=NOW_NAIVE,
            )
        )
        await holder.flush()  # uncommitted: holds the FK key-share lock on retired_b
        prune_task = asyncio.create_task(
            prune.run_commit(
                AsyncSessionLocal, batch_size=1, only=["news"], scope=SCOPE
            )
        )
        await asyncio.sleep(1.0)  # let the prune reach its candidate lock
        await holder.commit()
        await prune_task

    async with AsyncSessionLocal() as session:
        assert await _ids(session, NewsArticle, [later_id]) == {later_id}
        link = (
            await session.execute(
                select(SymbolNewsRelevance.feed_source).where(
                    SymbolNewsRelevance.article_id == later_id,
                    SymbolNewsRelevance.feed_source == KEPT_FEED,
                )
            )
        ).first()
        assert link is not None


# --- retention (hk 8672) ----------------------------------------------------

RET_NOW = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
RET_SCOPE = prune.PruneScope(marker=MARK)
RET_RUN_MARKET = f"T{MARK}"[:20]


def _days_ago(days: int) -> datetime:
    return RET_NOW - timedelta(days=days)


async def _seed_retention(session) -> dict[str, object]:
    def article(feed: str, tag: str, seen_days: int | None, created_days: int = 1):
        return NewsArticle(
            url=f"https://example.invalid/prune/{MARK}/ret-{tag}",
            title=f"prune retention {tag}",
            market="kr",
            feed_source=feed,
            first_received_at=None if seen_days is None else _days_ago(seen_days),
            scraped_at=NOW_NAIVE,
            created_at=(RET_NOW - timedelta(days=created_days)).replace(tzinfo=None),
        )

    old_general = article("naver_item_news", "old-general", 40)
    old_pending = article("naver_item_news", "old-pending", 40)
    old_judged = article("naver_item_news", "old-judged", 40)
    old_mainnews_60 = article("http_naver_mstock_mainnews", "mainnews-60", 60)
    old_mainnews_120 = article("http_naver_mstock_mainnews", "mainnews-120", 120)
    fresh = article("naver_item_news", "fresh", 1)
    # first_received_at NULL: the effective time is created_at read as UTC.
    fallback = article("finnhub_company_news", "fallback", None, created_days=40)
    session.add_all(
        [
            old_general,
            old_pending,
            old_judged,
            old_mainnews_60,
            old_mainnews_120,
            fresh,
            fallback,
        ]
    )
    await session.flush()

    symbol = f"R{MARK}"
    session.add(
        SymbolNewsRelevance(
            article_id=old_pending.id,
            market="kr",
            symbol=symbol,
            feed_source="naver_item_news",
            first_seen_at=NOW_NAIVE,
            status="pending",
            created_at=NOW_NAIVE,
            updated_at=NOW_NAIVE,
        )
    )
    session.add(
        SymbolNewsRelevance(
            article_id=old_judged.id,
            market="kr",
            symbol=symbol,
            feed_source="naver_item_news",
            first_seen_at=NOW_NAIVE,
            status="confirmed",
            created_at=NOW_NAIVE,
            updated_at=NOW_NAIVE,
        )
    )

    # Ingestion runs for a market only this test uses. The newest run is kept even
    # though it is older than the window; the older one is deleted.
    older = NewsIngestionRun(
        run_uuid=f"{MARK}-run-older",
        market=RET_RUN_MARKET,
        feed_set="fixture",
        status="success",
        created_at=(RET_NOW - timedelta(days=50)).replace(tzinfo=None),
    )
    newest = NewsIngestionRun(
        run_uuid=f"{MARK}-run-newest",
        market=RET_RUN_MARKET,
        feed_set="fixture",
        status="success",
        created_at=(RET_NOW - timedelta(days=50)).replace(tzinfo=None),
    )
    session.add_all([older, newest])
    await session.commit()
    return {
        "old_general": old_general.id,
        "old_pending": old_pending.id,
        "old_judged": old_judged.id,
        "old_mainnews_60": old_mainnews_60.id,
        "old_mainnews_120": old_mainnews_120.id,
        "fresh": fresh.id,
        "fallback": fallback.id,
        "older_run": older.id,
        "newest_run": newest.id,
    }


async def _cleanup_retention(session) -> None:
    await session.execute(
        delete(NewsIngestionRun).where(NewsIngestionRun.run_uuid.contains(MARK))
    )
    await session.execute(
        delete(NewsArticle).where(
            NewsArticle.url.like(f"https://example.invalid/prune/{MARK}/ret-%")
        )
    )
    await session.commit()


@pytest_asyncio.fixture
async def retention_seeded():
    async with AsyncSessionLocal() as session:
        ids = await _seed_retention(session)
    try:
        yield ids
    finally:
        async with AsyncSessionLocal() as session:
            await _cleanup_retention(session)


async def test_retention_preview_counts_and_writes_nothing(retention_seeded) -> None:
    report = await prune.run_retention_preview(AsyncSessionLocal, now=RET_NOW)
    news = report["categories"]["news_retention"]
    assert news["by_feed"]["naver_item_news"]["protected_judged"] >= 1
    assert news["by_feed"]["naver_item_news"]["expired"] >= 3
    async with AsyncSessionLocal() as session:
        assert retention_seeded["old_general"] in await _ids(
            session, NewsArticle, [retention_seeded["old_general"]]
        )


async def test_retention_commit_applies_the_protection_and_mainnews_rule(
    retention_seeded,
) -> None:
    report = await prune.run_retention_commit(
        AsyncSessionLocal, now=RET_NOW, batch_size=1, scope=RET_SCOPE
    )
    news = report["categories"]["news_retention"]
    # old_general, old_pending, fallback and mainnews-120 are deleted; the judged
    # article, mainnews-60, fresh and the newest run are not.
    assert news["articles_deleted"] == 4
    assert news["dependents_deleted"]["symbol_news_relevance"] == 1
    assert report["categories"]["news_ingestion_runs"]["runs_deleted"] == 1

    async with AsyncSessionLocal() as session:
        survivors = await _ids(
            session,
            NewsArticle,
            [
                retention_seeded[key]
                for key in (
                    "old_general",
                    "old_pending",
                    "old_judged",
                    "old_mainnews_60",
                    "old_mainnews_120",
                    "fresh",
                    "fallback",
                )
            ],
        )
        assert retention_seeded["old_judged"] in survivors
        assert retention_seeded["old_mainnews_60"] in survivors
        assert retention_seeded["fresh"] in survivors
        for gone in ("old_general", "old_pending", "old_mainnews_120", "fallback"):
            assert retention_seeded[gone] not in survivors
        runs = await _ids(
            session,
            NewsIngestionRun,
            [retention_seeded["older_run"], retention_seeded["newest_run"]],
        )
        assert retention_seeded["newest_run"] in runs
        assert retention_seeded["older_run"] not in runs


async def test_retention_second_run_deletes_nothing(retention_seeded) -> None:
    await prune.run_retention_commit(
        AsyncSessionLocal, now=RET_NOW, batch_size=2, scope=RET_SCOPE
    )
    second = await prune.run_retention_commit(
        AsyncSessionLocal, now=RET_NOW, batch_size=2, scope=RET_SCOPE
    )
    assert second["categories"]["news_retention"]["articles_deleted"] == 0
    assert second["categories"]["news_ingestion_runs"]["runs_deleted"] == 0
