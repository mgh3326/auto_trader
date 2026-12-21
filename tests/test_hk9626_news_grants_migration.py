"""Contract tests for the Fillwire KR news grants (hk 9626)."""

import re

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261221_hk9626_news_grants"
PREVIOUS = "20261221_hk9610_mock_grants"
WRITER = "at_marketdata_writer"
LOGIN = "fillwire_marketdata_login"
SELECT_COLUMNS = {
    "public.manual_holdings": {"ticker", "market_type"},
    "review.trade_journals": {"symbol", "status", "account_type", "instrument_type"},
    "public.instruments": {"id", "symbol", "name", "type", "is_active"},
    "public.user_watch_items": {"id", "instrument_id", "user_id", "is_active"},
    "review.investment_watch_alerts": {"symbol", "market", "status", "valid_until"},
    "public.invest_momentum_event_snapshots": {"symbol", "market", "trading_date"},
}
CONFLICT_SELECT_COLUMNS = {
    "public.symbol_news_relevance": {"article_id", "market", "symbol"},
    "public.news_article_related_symbols": {
        "article_id",
        "market",
        "symbol",
        "source",
    },
}
NEWS_UPDATE_COLUMNS = {
    "title",
    "source",
    "summary",
    "article_published_at",
    "published_at_raw",
    "published_offset",
    "published_at",
    "published_precision",
    "published_at_reason",
    "provider_article_id",
    "feed_source",
    "revised_at",
    "updated_at",
}
NEWS_SEQUENCE = "public.news_articles_id_seq"
INSERT_SEQUENCES = {
    "public.symbol_news_relevance_id_seq",
    "public.news_article_related_symbols_id_seq",
}
INSERT_COLUMNS = {
    "public.symbol_news_relevance": {
        "article_id",
        "market",
        "symbol",
        "feed_source",
        "first_seen_at",
        "hints",
        "created_at",
        "updated_at",
    },
    "public.news_article_related_symbols": {
        "article_id",
        "market",
        "symbol",
        "display_name",
        "source",
        "matched_term",
        "score",
        "rank",
        "raw",
        "relation_type",
        "relation_evidence",
        "created_at",
    },
}


def _migration():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return directory.get_revision(REVISION).module


def _offline_sql_downgrade(migration) -> str:
    original = migration.upgrade
    try:
        migration.upgrade = migration.downgrade
        return offline_sql(migration)
    finally:
        migration.upgrade = original


def _grants(sql: str) -> set[str]:
    return set(re.findall(rf"GRANT (.+?) TO {WRITER};", sql))


def _revokes(sql: str) -> set[str]:
    return set(re.findall(rf"REVOKE (.+?) FROM {WRITER};", sql))


def test_revision_chains_after_hk9610_and_keeps_single_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)

    assert migration.down_revision == PREVIOUS
    assert migration.revision == REVISION
    assert len(directory.get_heads()) == 1


def test_grants_are_exact_and_downgrade_revokes_the_same_set() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    downgrade = _offline_sql_downgrade(migration)

    expected = {
        f"SELECT ({', '.join(columns)}) ON TABLE {table}"
        for table, columns in migration.SELECT_COLUMNS.items()
    }
    expected |= {
        "SELECT, INSERT ON TABLE public.news_articles",
        f"UPDATE ({', '.join(migration.NEWS_UPDATE_COLUMNS)}) ON TABLE public.news_articles",
        f"USAGE, SELECT ON SEQUENCE {NEWS_SEQUENCE}",
        *(f"USAGE ON SEQUENCE {sequence}" for sequence in INSERT_SEQUENCES),
    }
    expected |= {
        f"INSERT ({', '.join(columns)}) ON TABLE {table}"
        for table, columns in migration.INSERT_COLUMNS.items()
    }

    assert _grants(upgrade) == expected
    assert _revokes(downgrade) == expected
    assert "first_received_at" not in upgrade
    assert "SELECT ON TABLE public.symbol_news_relevance" not in upgrade
    assert "SELECT ON TABLE public.news_article_related_symbols" not in upgrade


def test_conflict_keys_and_collection_inserts_are_column_scoped() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    expected_selects = {
        f"SELECT ({', '.join(columns)}) ON TABLE {table}"
        for table, columns in migration.SELECT_COLUMNS.items()
    }
    expected_inserts = {
        f"INSERT ({', '.join(columns)}) ON TABLE {table}"
        for table, columns in migration.INSERT_COLUMNS.items()
    }

    assert expected_selects <= _grants(upgrade)
    assert expected_inserts <= _grants(upgrade)
    relevance_insert = next(
        grant
        for grant in _grants(upgrade)
        if grant.startswith("INSERT (")
        and "ON TABLE public.symbol_news_relevance" in grant
    )
    relevance_columns = set(
        relevance_insert.removeprefix("INSERT (").split(") ON TABLE", 1)[0].split(", ")
    )
    for protected_column in (
        "judged_by",
        "judged_at",
        "status",
        "relationship",
        "relevance",
        "price_relevance",
        "score",
        "reason",
    ):
        assert protected_column not in relevance_columns


def test_writer_news_guard_enforces_kr_row_scope() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    downgrade = _offline_sql_downgrade(migration)

    assert f"CREATE TRIGGER {migration.NEWS_WRITE_GUARD_TRIGGER}" in upgrade
    assert "BEFORE INSERT OR UPDATE ON public.news_articles" in upgrade
    assert upgrade.count("AND NOT active_role.rolsuper") == 2
    assert upgrade.count("AS active_role") == 2
    assert "current_role" not in upgrade
    assert "NEW.market IS DISTINCT FROM 'kr'" in upgrade
    assert "at_marketdata_writer may write only KR news rows" in upgrade
    assert f"DROP TRIGGER IF EXISTS {migration.NEWS_WRITE_GUARD_TRIGGER}" in downgrade
    assert f"CREATE TRIGGER {migration.SYMBOL_RELEVANCE_GUARD_TRIGGER}" in upgrade
    assert f"CREATE TRIGGER {migration.RELATED_SYMBOL_GUARD_TRIGGER}" in upgrade
    assert "article_market IS DISTINCT FROM NEW.market" in upgrade
    assert "at_marketdata_writer may insert only KR links for KR articles" in upgrade
    assert (
        f"DROP TRIGGER IF EXISTS {migration.RELATED_SYMBOL_GUARD_TRIGGER}" in downgrade
    )
    assert (
        f"DROP TRIGGER IF EXISTS {migration.SYMBOL_RELEVANCE_GUARD_TRIGGER}"
        in downgrade
    )


def test_grants_require_group_and_login_and_warn_when_missing() -> None:
    upgrade = offline_sql(_migration())

    assert f"rolname = '{WRITER}'" in upgrade
    assert f"rolname = '{LOGIN}'" in upgrade
    assert "Market-data grants skipped: KR news group or login is absent" in upgrade


def test_requested_columns_exist_on_models_and_test_is_sharded() -> None:
    from app.models.invest_momentum_event_snapshot import InvestMomentumEventSnapshot
    from app.models.investment_reports import InvestmentWatchAlert
    from app.models.manual_holdings import ManualHolding
    from app.models.news import NewsArticle, NewsArticleRelatedSymbol
    from app.models.symbol_news_relevance import SymbolNewsRelevance
    from app.models.trade_journal import TradeJournal
    from app.models.trading import Instrument, UserWatchItem

    model_tables = {
        "public.manual_holdings": ManualHolding.__table__,
        "review.trade_journals": TradeJournal.__table__,
        "public.instruments": Instrument.__table__,
        "public.user_watch_items": UserWatchItem.__table__,
        "review.investment_watch_alerts": InvestmentWatchAlert.__table__,
        "public.invest_momentum_event_snapshots": InvestMomentumEventSnapshot.__table__,
        "public.symbol_news_relevance": SymbolNewsRelevance.__table__,
        "public.news_article_related_symbols": NewsArticleRelatedSymbol.__table__,
    }
    for table, columns in SELECT_COLUMNS.items():
        assert columns <= set(model_tables[table].columns.keys()), table
    assert set(NEWS_UPDATE_COLUMNS) <= set(NewsArticle.__table__.columns.keys())
    for table, columns in CONFLICT_SELECT_COLUMNS.items():
        assert columns <= set(model_tables[table].columns.keys()), table
    for table, columns in INSERT_COLUMNS.items():
        assert columns <= set(model_tables[table].columns.keys()), table
    assert SymbolNewsRelevance.__table__.c.status.server_default is not None

    test_file = "tests/test_hk9626_news_grants_migration.py"
    manifests = sorted((ROOT / "ci_shards").glob("shard-*.txt"))
    assignments = [
        manifest.name
        for manifest in manifests
        if test_file in manifest.read_text(encoding="utf-8").splitlines()
    ]
    assert len(assignments) == 1


def test_requested_relations_exist_in_alembic_history() -> None:
    history = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (ROOT / "alembic" / "versions").glob("*.py")
        if path.name != "20261221_hk9626_news_grants.py"
    )
    for table in (*SELECT_COLUMNS, *CONFLICT_SELECT_COLUMNS, "public.news_articles"):
        schema, name = table.split(".")
        assert re.search(rf"{schema}\.{name}|['\"]{name}['\"]", history), table


def test_contract_documents_role_miss_replay_and_writer_verification() -> None:
    contract = (ROOT / "docs/contracts/market-data-writer.md").read_text(
        encoding="utf-8"
    )

    assert (
        "uv run alembic upgrade --sql "
        "20261221_hk9610_mock_grants:20261221_hk9626_news_grants"
    ) in contract
    assert "object owner가 출력의 grant DO" in contract
    assert "fillwire_marketdata_login" in contract
    assert "비-KR 기사 갱신이 trigger에서 거부되는지 확인" in contract


def test_ci_roundtrip_exercises_writer_link_retries_and_scope() -> None:
    ci_check = (ROOT / "tests/ci/check_minute_storage.py").read_text(encoding="utf-8")

    assert 'NEWS_WRITER_REVISION = "20261221_hk9626_news_grants"' in ci_check
    assert "SET LOCAL ROLE fillwire_marketdata_login" in ci_check
    assert "ON CONFLICT (article_id, market, symbol) DO NOTHING" in ci_check
    assert "ON CONFLICT (article_id, market, symbol, source) DO NOTHING" in ci_check
    assert "writer-scope trigger accepted a non-KR news write" in ci_check
    assert "CREATE ROLE hk9626_ci_app NOLOGIN NOSUPERUSER" in ci_check
    assert "SET LOCAL ROLE hk9626_ci_app" in ci_check
    assert "CI US edit" in ci_check
    assert "await transaction.rollback()" in ci_check
