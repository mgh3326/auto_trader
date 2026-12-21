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
    "public.symbol_news_relevance": ("article_id", "market", "symbol"),
    "public.news_article_related_symbols": (
        "article_id",
        "market",
        "symbol",
        "source",
    ),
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
INSERT_COLUMNS = {
    "public.symbol_news_relevance": (
        "article_id",
        "market",
        "symbol",
        "feed_source",
        "first_seen_at",
        "hints",
        "created_at",
        "updated_at",
    ),
    "public.news_article_related_symbols": (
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
    ),
}
NEWS_SEQUENCE = "public.news_articles_id_seq"
INSERT_SEQUENCES = (
    "public.symbol_news_relevance_id_seq",
    "public.news_article_related_symbols_id_seq",
)
NEWS_WRITE_GUARD_FUNCTION = "public.guard_marketdata_writer_kr_news_article"
NEWS_WRITE_GUARD_TRIGGER = "trg_marketdata_writer_kr_news_article_guard"
NEWS_LINK_GUARD_FUNCTION = "public.guard_marketdata_writer_kr_news_link"
SYMBOL_RELEVANCE_GUARD_TRIGGER = "trg_marketdata_writer_kr_symbol_news_relevance_guard"
RELATED_SYMBOL_GUARD_TRIGGER = "trg_marketdata_writer_kr_related_symbol_guard"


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


def _install_news_write_guard() -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {NEWS_WRITE_GUARD_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            writer_member boolean;
        BEGIN
            SELECT pg_catalog.pg_has_role(current_user, writer.oid, 'member')
                   AND NOT current_role.rolsuper
              INTO writer_member
              FROM pg_catalog.pg_roles AS writer
              JOIN pg_catalog.pg_roles AS current_role
                ON current_role.rolname = current_user
             WHERE writer.rolname = '{WRITER}';

            IF COALESCE(writer_member, false)
               AND NEW.market IS DISTINCT FROM 'kr' THEN
                RAISE EXCEPTION 'at_marketdata_writer may write only KR news rows';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute(f"""
        CREATE TRIGGER {NEWS_WRITE_GUARD_TRIGGER}
        BEFORE INSERT OR UPDATE ON {NEWS_TABLE}
        FOR EACH ROW
        EXECUTE FUNCTION {NEWS_WRITE_GUARD_FUNCTION}();
    """)


def _remove_news_write_guard() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {NEWS_WRITE_GUARD_TRIGGER} ON {NEWS_TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {NEWS_WRITE_GUARD_FUNCTION}()")


def _install_news_link_guards() -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {NEWS_LINK_GUARD_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            writer_member boolean;
            article_market text;
        BEGIN
            SELECT pg_catalog.pg_has_role(current_user, writer.oid, 'member')
                   AND NOT current_role.rolsuper
              INTO writer_member
              FROM pg_catalog.pg_roles AS writer
              JOIN pg_catalog.pg_roles AS current_role
                ON current_role.rolname = current_user
             WHERE writer.rolname = '{WRITER}';

            IF COALESCE(writer_member, false) THEN
                SELECT market
                  INTO article_market
                  FROM {NEWS_TABLE}
                 WHERE id = NEW.article_id;

                IF NEW.market IS DISTINCT FROM 'kr'
                   OR article_market IS DISTINCT FROM NEW.market THEN
                    RAISE EXCEPTION
                        'at_marketdata_writer may insert only KR links for KR articles';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute(f"""
        CREATE TRIGGER {SYMBOL_RELEVANCE_GUARD_TRIGGER}
        BEFORE INSERT ON public.symbol_news_relevance
        FOR EACH ROW
        EXECUTE FUNCTION {NEWS_LINK_GUARD_FUNCTION}();
    """)
    op.execute(f"""
        CREATE TRIGGER {RELATED_SYMBOL_GUARD_TRIGGER}
        BEFORE INSERT ON public.news_article_related_symbols
        FOR EACH ROW
        EXECUTE FUNCTION {NEWS_LINK_GUARD_FUNCTION}();
    """)


def _remove_news_link_guards() -> None:
    op.execute(
        f"DROP TRIGGER IF EXISTS {RELATED_SYMBOL_GUARD_TRIGGER} "
        "ON public.news_article_related_symbols"
    )
    op.execute(
        f"DROP TRIGGER IF EXISTS {SYMBOL_RELEVANCE_GUARD_TRIGGER} "
        "ON public.symbol_news_relevance"
    )
    op.execute(f"DROP FUNCTION IF EXISTS {NEWS_LINK_GUARD_FUNCTION}()")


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
        _table_statement(verb, direction, f"INSERT ({', '.join(columns)})", table)
        for table, columns in INSERT_COLUMNS.items()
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
    _install_news_write_guard()
    _install_news_link_guards()
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
    _remove_news_link_guards()
    _remove_news_write_guard()
