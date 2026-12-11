"""Unit tests for scripts/prune_nonprice_history.py (hk 5751, hk 8672).

Selection, batch bounds, the ended-feed list (no held feed since hk 8672), the
retention cutoffs and predicates, and the preview's no-write property. No
database: the batched steps are driven by a fake, and the previews run against
a fake session that records every statement it executes. The commit-side SQL
(locks, dependents, protection, the newest-run keep) is proved by the CI
database test.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.dml import Delete

from app.models.market_valuation_snapshot import MarketValuationSnapshot
from app.services.market_valuation_snapshots.repository import (
    MarketValuationSnapshotsRepository,
    superseded_by_newer_row,
)
from scripts import prune_nonprice_history as prune

pytestmark = pytest.mark.unit

EXPECTED_RETIRED_FEEDS = {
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
}
KEPT_FEEDS = {
    "naver_item_news",
    "finnhub_company_news",
    "finnhub_general_news",
}


# --- selection --------------------------------------------------------------


def test_news_selection_is_exactly_the_ended_feed_list() -> None:
    selected = prune.news_feeds_to_delete()
    assert set(selected) == EXPECTED_RETIRED_FEEDS
    assert len(selected) == len(set(selected)) == 22


def test_ended_feeds_are_selected_by_default_with_no_hold() -> None:
    # hk 8672 (dr-8670-1) removed the hold on the aggregate feed.
    selected = prune.news_feeds_to_delete()
    for feed in (
        "http_naver_stock_aggregate",
        "research_on_demand_naver",
        "research_on_demand_finnhub",
        "rss_coindesk",
        "rss_cointelegraph",
    ):
        assert feed in selected
    assert not hasattr(prune, "HELD_NEWS_FEEDS")
    assert not hasattr(prune, "held_news_feeds_not_allowed")


def test_kept_feeds_are_never_selected() -> None:
    selected = set(prune.news_feeds_to_delete())
    assert selected.isdisjoint(KEPT_FEEDS)


def test_mainnews_is_never_an_ended_feed() -> None:
    assert prune.MAINNEWS_FEED not in prune.NEWS_RETIRED_FEEDS
    assert prune.MAINNEWS_FEED not in prune.NEWS_KEPT_FEEDS


# --- retention cutoffs (hk 8672) --------------------------------------------


def test_retention_windows_are_30_days_and_90_days_for_mainnews() -> None:
    now = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
    cutoffs = prune.retention_cutoffs(now)
    assert cutoffs.general == datetime(2026, 11, 11, 3, 0, tzinfo=UTC)
    assert cutoffs.mainnews == datetime(2026, 9, 12, 3, 0, tzinfo=UTC)
    assert prune.RETENTION_DAYS == 30
    assert prune.MAINNEWS_RETENTION_DAYS == 90


def test_retention_cutoffs_are_computed_in_utc_whatever_the_input_zone() -> None:
    kst = timezone(timedelta(hours=9))
    now = datetime(2026, 12, 11, 12, 0, tzinfo=kst)  # 03:00 UTC
    cutoffs = prune.retention_cutoffs(now)
    assert cutoffs.general == datetime(2026, 11, 11, 3, 0, tzinfo=UTC)


def test_retention_refuses_a_naive_now() -> None:
    with pytest.raises(prune.PruneInputError):
        prune.retention_cutoffs(datetime(2026, 12, 11, 3, 0))


def test_retention_cutoffs_report_has_no_article_data() -> None:
    cutoffs = prune.retention_cutoffs(datetime(2026, 12, 11, 3, 0, tzinfo=UTC))
    assert set(cutoffs.as_report()) == {"news_general_before", "news_mainnews_before"}


def _where_sql(clause: Any) -> str:
    return str(clause.compile(dialect=postgresql.dialect()))


def test_expiry_predicate_uses_first_received_then_created_at_as_utc() -> None:
    cutoffs = prune.retention_cutoffs(datetime(2026, 12, 11, 3, 0, tzinfo=UTC))
    sql = _where_sql(prune._retention_expired(cutoffs))
    assert "coalesce(news_articles.first_received_at, timezone(" in sql
    assert "news_articles.created_at" in sql
    assert "news_articles.feed_source = " in sql
    assert "IS DISTINCT FROM" in sql


def test_judged_predicate_protects_confirmed_and_excluded_only() -> None:
    sql = _where_sql(prune._judged_link_exists())
    assert "symbol_news_relevance.status IN" in sql
    compiled = prune._judged_link_exists().compile(
        dialect=postgresql.dialect(), compile_kwargs={"render_postcompile": True}
    )
    statuses = {v for k, v in compiled.params.items() if k.startswith("status_")}
    assert statuses == {"confirmed", "excluded"}
    assert "pending" not in statuses


def test_newest_run_keep_subquery_is_not_correlated_to_the_outer_table() -> None:
    sql = _where_sql(prune._newest_run_ids())
    assert "max(news_ingestion_runs.id)" in sql
    assert "GROUP BY news_ingestion_runs.market" in sql
    # correlate(None) keeps the inner FROM, so the subquery is the true per-market max.
    assert "FROM news_ingestion_runs" in sql


def test_retention_is_a_separate_mode_outside_the_default_categories() -> None:
    assert prune.RETENTION_CATEGORIES == (
        prune.CATEGORY_NEWS_RETENTION,
        prune.CATEGORY_NEWS_INGESTION_RUNS,
    )
    assert not set(prune.RETENTION_CATEGORIES) & set(prune.ALL_CATEGORIES)


def test_market_event_triples_are_the_three_retired_ones() -> None:
    assert set(prune.MARKET_EVENT_RETIRED_TRIPLES) == {
        ("tradingview", "economic", "global"),
        ("forexfactory", "economic", "global"),
        ("wisefn", "earnings", "kr"),
    }


def test_dart_and_finnhub_market_events_are_not_selected() -> None:
    selected_sources = {source for source, _, _ in prune.MARKET_EVENT_RETIRED_TRIPLES}
    assert "dart" not in selected_sources
    assert "finnhub" not in selected_sources


def test_only_option_rejects_unknown_category() -> None:
    with pytest.raises(prune.PruneInputError):
        prune._selected_categories(["news", "snapshots"])
    assert prune._selected_categories(None) == prune.ALL_CATEGORIES
    assert prune._selected_categories(["toss_valuation"]) == ("toss_valuation",)


def test_batch_size_bounds() -> None:
    assert prune.batch_size_or_raise(1) == 1
    assert prune.batch_size_or_raise(prune.MAX_BATCH_SIZE) == prune.MAX_BATCH_SIZE
    for bad in (0, -1, prune.MAX_BATCH_SIZE + 1):
        with pytest.raises(prune.PruneInputError):
            prune.batch_size_or_raise(bad)


# --- batching ---------------------------------------------------------------


class _FakeTable:
    """Stands in for a table: ids ascending, steps honour cursor and size."""

    def __init__(self, ids: list[int], *, dependents_per_row: int = 0) -> None:
        self.remaining = sorted(ids)
        self.dependents_per_row = dependents_per_row
        self.step_sizes: list[int] = []

    async def step(self, after: int, size: int) -> prune.StepResult:
        self.step_sizes.append(size)
        chunk = [i for i in self.remaining if i > after][:size]
        if not chunk:
            return prune.StepResult(selected=0, deleted=0, last_id=None)
        self.remaining = [i for i in self.remaining if i not in chunk]
        return prune.StepResult(
            selected=len(chunk),
            deleted=len(chunk),
            last_id=chunk[-1],
            dependents={"dep": self.dependents_per_row * len(chunk)},
        )


def test_run_batches_walks_every_row_in_bounded_batches() -> None:
    table = _FakeTable(list(range(1, 24)), dependents_per_row=2)
    total, dependents, batches = asyncio.run(prune.run_batches(table.step, 5))
    assert total == 23
    assert batches == 5  # 5+5+5+5+3
    assert dependents == {"dep": 46}
    assert all(size == 5 for size in table.step_sizes)
    assert table.remaining == []


def test_run_batches_is_a_no_op_on_empty_input() -> None:
    table = _FakeTable([])
    assert asyncio.run(prune.run_batches(table.step, 10)) == (0, {}, 0)


def test_second_run_over_the_same_rows_deletes_nothing() -> None:
    table = _FakeTable([1, 2, 3])
    asyncio.run(prune.run_batches(table.step, 2))
    second = asyncio.run(prune.run_batches(table.step, 2))
    assert second == (0, {}, 0)


def test_run_batches_refuses_a_batch_that_deleted_fewer_rows_than_selected() -> None:
    async def racing_step(after: int, size: int) -> prune.StepResult:
        if after:
            return prune.StepResult(selected=0, deleted=0, last_id=None)
        return prune.StepResult(selected=3, deleted=2, last_id=3)

    with pytest.raises(RuntimeError, match="deleted 2 of 3"):
        asyncio.run(prune.run_batches(racing_step, 10))


def test_run_batches_refuses_a_cursor_that_does_not_advance() -> None:
    async def stuck_step(after: int, size: int) -> prune.StepResult:
        return prune.StepResult(selected=1, deleted=1, last_id=after)

    with pytest.raises(RuntimeError, match="cursor did not advance"):
        asyncio.run(prune.run_batches(stuck_step, 10))


def test_run_batches_refuses_a_batch_larger_than_its_bound() -> None:
    async def oversized(after: int, size: int) -> prune.StepResult:
        if after:
            return prune.StepResult(selected=0, deleted=0, last_id=None)
        return prune.StepResult(selected=size + 1, deleted=size + 1, last_id=9)

    with pytest.raises(RuntimeError, match="exceeded its bound"):
        asyncio.run(prune.run_batches(oversized, 4))


# --- preview writes nothing -------------------------------------------------


class _Result:
    def all(self) -> list[Any]:
        return []

    def scalar_one(self) -> int:
        return 0


class _FakeSession:
    def __init__(self, log: list[Any]) -> None:
        self._log = log

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, stmt: Any) -> _Result:
        self._log.append(stmt)
        return _Result()

    def begin(self) -> Any:  # a preview must never open a write transaction
        raise AssertionError("preview opened a transaction")


def test_preview_executes_only_selects() -> None:
    log: list[Any] = []
    report = asyncio.run(
        prune.run_preview(lambda: _FakeSession(log))  # type: ignore[arg-type]
    )
    assert report["mode"] == "preview"
    assert log, "preview should have counted something"
    assert not any(isinstance(stmt, Delete) for stmt in log)
    assert "held_feeds_kept" not in report["categories"]["news"]
    assert "held_news_feeds_kept" not in report


def test_retention_preview_executes_only_selects() -> None:
    log: list[Any] = []
    now = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
    report = asyncio.run(
        prune.run_retention_preview(lambda: _FakeSession(log), now=now)  # type: ignore[arg-type]
    )
    assert report["mode"] == "preview"
    assert report["retention"] is True
    assert log, "retention preview should have counted something"
    assert not any(isinstance(stmt, Delete) for stmt in log)
    assert set(report["categories"]) == {
        "news_retention",
        "news_ingestion_runs",
    }
    assert report["cutoffs"]["news_general_before"].startswith("2026-11-11T03:00")


def test_retention_only_with_only_is_an_input_error(monkeypatch, capsys) -> None:
    monkeypatch.setenv("PRUNE_TEST_DB_URL", "postgresql://u:p@localhost:5432/db")
    code = prune.main(
        ["--database-url-env", "PRUNE_TEST_DB_URL", "--retention", "--only", "news"]
    )
    assert code == prune.EXIT_ERROR
    assert "cannot be combined" in capsys.readouterr().err


# --- toss writer retention --------------------------------------------------


class _CapturingSession:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def execute(self, stmt: Any) -> Any:
        self.statements.append(stmt)

        class _R:
            rowcount = 0

        return _R()


def _compiled(stmt: Any) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


def test_prune_superseded_deletes_only_older_rows_of_the_same_source() -> None:
    session = _CapturingSession()
    repo = MarketValuationSnapshotsRepository(session)  # type: ignore[arg-type]
    asyncio.run(
        repo.prune_superseded(
            source="Toss_OpenAPI ",
            market=" KR ",
            symbols=[" aaa ", "AAA", "bbb"],
        )
    )
    assert len(session.statements) == 1
    stmt = session.statements[0]
    assert isinstance(stmt, Delete)
    sql = _compiled(stmt)
    assert "DELETE FROM market_valuation_snapshots" in sql
    assert "EXISTS" in sql
    compiled = stmt.compile(
        dialect=postgresql.dialect(), compile_kwargs={"render_postcompile": True}
    )
    params = compiled.params
    assert params["source_1"] == "toss_openapi"
    assert params["market_1"] == "kr"
    symbol_values = {v for k, v in params.items() if k.startswith("symbol_1")}
    assert symbol_values == {"AAA", "BBB"}


def test_prune_superseded_with_no_symbols_executes_nothing() -> None:
    session = _CapturingSession()
    repo = MarketValuationSnapshotsRepository(session)  # type: ignore[arg-type]
    assert (
        asyncio.run(
            repo.prune_superseded(source="toss_openapi", market="kr", symbols=[])
        )
        == 0
    )
    assert session.statements == []


def test_superseded_predicate_is_correlated_and_same_source_only() -> None:
    sql = _compiled(
        sa.select(MarketValuationSnapshot.id).where(
            superseded_by_newer_row("toss_openapi")
        )
    )
    assert (
        "market_valuation_snapshots_1.market = market_valuation_snapshots.market" in sql
    )
    assert (
        "market_valuation_snapshots_1.symbol = market_valuation_snapshots.symbol" in sql
    )
    assert "snapshot_date >" in sql
    assert "market_valuation_snapshots_1.id > market_valuation_snapshots.id" in sql


# --- review r1 hardening ----------------------------------------------------


def test_batch_size_cap_stays_below_the_asyncpg_bind_ceiling() -> None:
    # asyncpg allows 32,767 bind parameters per statement; one per id in an IN list.
    assert prune.MAX_BATCH_SIZE < 32_767


def test_in_transaction_count_check_names_the_safe_counts_only() -> None:
    with pytest.raises(RuntimeError, match="deleted 2 of 3 selected rows"):
        prune._require_all_deleted(3, 2)
    prune._require_all_deleted(3, 3)


def test_plain_postgres_dsn_is_normalized_to_asyncpg(monkeypatch) -> None:
    monkeypatch.setenv(
        "PRUNE_TEST_DB_URL", "postgresql://user:secret@localhost:5432/db"
    )
    url = prune._database_url("PRUNE_TEST_DB_URL")
    assert url.startswith("postgresql+asyncpg://user:secret@localhost:5432/db")


def test_non_postgres_url_is_rejected_without_echoing_it(monkeypatch) -> None:
    monkeypatch.setenv("PRUNE_TEST_DB_URL", "mysql://user:secret@localhost/db")
    with pytest.raises(prune.PruneInputError) as excinfo:
        prune._database_url("PRUNE_TEST_DB_URL")
    assert "secret" not in str(excinfo.value)
