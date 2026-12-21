"""hk 9626: grant Fillwire the KR news collection read and write path."""

# expand-contract: contract-step 9626

from alembic import op

revision = "20261221_hk9626_news_grants"
down_revision = "20261221_hk9610_mock_grants"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
WRITER_LOGIN = "fillwire_marketdata_login"

SELECT_COLUMNS = {
    "public.manual_holdings": ("ticker", "market_type"),
    "review.trade_journals": (
        "symbol",
        "status",
        "account_type",
        "instrument_type",
    ),
    "public.instruments": ("id", "symbol", "name", "type", "is_active"),
    "public.user_watch_items": ("id", "instrument_id", "user_id", "is_active"),
    "review.investment_watch_alerts": ("symbol", "market", "status", "valid_until"),
    "public.invest_momentum_event_snapshots": ("symbol", "market", "trading_date"),
}
NEWS_TABLE = "public.news_articles"
NEWS_UPDATE_COLUMNS = (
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
)
INSERT_TABLES = (
    "public.symbol_news_relevance",
    "public.news_article_related_symbols",
)
NEWS_SEQUENCE = "public.news_articles_id_seq"
INSERT_SEQUENCES = (
    "public.symbol_news_relevance_id_seq",
    "public.news_article_related_symbols_id_seq",
)


def _table_statement(verb: str, direction: str, privilege: str, table: str) -> str:
    return f"""
        IF pg_catalog.to_regclass('{table}') IS NOT NULL THEN
            {verb} {privilege} ON TABLE {table} {direction} {WRITER};
        ELSIF current_user = 'at_migration_owner' AND '{verb}' = 'GRANT' THEN
            RAISE EXCEPTION 'Missing KR news grant object {table}';
        END IF;
    """


def _sequence_statement(
    verb: str, direction: str, privilege: str, sequence: str
) -> str:
    return f"""
        IF pg_catalog.to_regclass('{sequence}') IS NOT NULL THEN
            {verb} {privilege} ON SEQUENCE {sequence} {direction} {WRITER};
        ELSIF current_user = 'at_migration_owner' AND '{verb}' = 'GRANT' THEN
            RAISE EXCEPTION 'Missing KR news grant object {sequence}';
        END IF;
    """


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    statements = [
        _table_statement(verb, direction, f"SELECT ({', '.join(columns)})", table)
        for table, columns in SELECT_COLUMNS.items()
    ]
    statements.extend(
        (
            _table_statement(verb, direction, "SELECT, INSERT", NEWS_TABLE),
            _table_statement(
                verb,
                direction,
                f"UPDATE ({', '.join(NEWS_UPDATE_COLUMNS)})",
                NEWS_TABLE,
            ),
        )
    )
    statements.extend(
        _table_statement(verb, direction, "INSERT", table) for table in INSERT_TABLES
    )
    statements.append(
        _sequence_statement(verb, direction, "USAGE, SELECT", NEWS_SEQUENCE)
    )
    statements.extend(
        _sequence_statement(verb, direction, "USAGE", sequence)
        for sequence in INSERT_SEQUENCES
    )

    group_check = (
        f"EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}')"
    )
    if grant:
        group_check += (
            f" AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles "
            f"WHERE rolname = '{WRITER_LOGIN}')"
        )
        absent_message = "Market-data grants skipped: KR news group or login is absent"
    body = f"""
        IF {group_check} THEN
            {"".join(statements)}
        {"ELSE RAISE WARNING " + repr(absent_message) + ";" if grant else ""}
        END IF;
    """
    op.execute(f"""
        DO $$
        BEGIN
            {body}
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
