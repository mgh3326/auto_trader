"""hk 9631: grant Fillwire narrow market-data writer column access."""

# expand-contract: contract-step 9631

from alembic import op

revision = "20261221_hk9631_writer_grants"
down_revision = "20261221_hk9626_news_grants"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
WRITER_LOGIN = "fillwire_marketdata_login"

# The universe syncs hydrate ORM rows before deciding whether to update them;
# SQLAlchemy therefore reads every model column, not only explicitly compared fields.
SELECT_COLUMNS = {
    "public.kr_symbol_trading_flags": (
        "symbol",
        "category",
        "state",
        "raw_code",
        "reason_code",
        "effective_date",
        "source",
        "observed_at",
    ),
    "public.krx_official_daily": ("symbol", "session_date"),
    "public.krx_official_daily_market_completions": (
        "session_date",
        "market",
        "first_received_at",
    ),
    "public.kr_symbol_universe": (
        "symbol",
        "name",
        "exchange",
        "nxt_eligible",
        "is_active",
        "sector_id",
        "sector_updated_at",
        "security_type",
        "is_common_share",
        "listing_status",
        "list_date",
        "delist_date",
        "shares_outstanding",
        "leverage_factor",
        "krx_trading_suspended",
        "nxt_trading_suspended",
        "isin",
        "toss_master_updated_at",
        "created_at",
        "updated_at",
    ),
    "public.us_symbol_universe": (
        "symbol",
        "exchange",
        "name_kr",
        "name_en",
        "is_active",
        "is_common_stock",
        "sector_id",
        "sector_updated_at",
        "security_type",
        "is_common_share",
        "listing_status",
        "list_date",
        "delist_date",
        "shares_outstanding",
        "leverage_factor",
        "isin",
        "toss_master_updated_at",
        "created_at",
        "updated_at",
    ),
    "public.upbit_symbol_universe": (
        "market",
        "quote_currency",
        "base_currency",
        "korean_name",
        "english_name",
        "market_warning",
        "market_event",
        "market_event_observed_at",
        "is_active",
        "created_at",
        "updated_at",
    ),
}
INSERT_COLUMNS = {
    "public.kr_symbol_trading_flags": (
        "symbol",
        "category",
        "state",
        "raw_code",
        "reason_code",
        "effective_date",
        "source",
        "observed_at",
    ),
    "public.krx_official_daily": (
        "symbol",
        "session_date",
        "market",
        "name",
        "open_price",
        "high_price",
        "low_price",
        "close_price",
        "volume",
        "trade_value",
        "market_cap",
        "listed_shares",
        "full_day_zero_volume",
        "field_reasons",
        "source",
        "first_received_at",
    ),
    "public.krx_official_daily_market_completions": (
        "session_date",
        "market",
        "first_received_at",
        "row_count",
        "rejected_count",
    ),
    # ORM flush inserts explicit NULL for unset columns without defaults.
    "public.kr_symbol_universe": (
        "symbol",
        "name",
        "exchange",
        "nxt_eligible",
        "is_active",
        "sector_id",
        "sector_updated_at",
        "security_type",
        "is_common_share",
        "listing_status",
        "list_date",
        "delist_date",
        "shares_outstanding",
        "leverage_factor",
        "krx_trading_suspended",
        "nxt_trading_suspended",
        "isin",
        "toss_master_updated_at",
    ),
    "public.us_symbol_universe": (
        "symbol",
        "exchange",
        "name_kr",
        "name_en",
        "is_active",
        "is_common_stock",
        "sector_id",
        "sector_updated_at",
        "security_type",
        "is_common_share",
        "listing_status",
        "list_date",
        "delist_date",
        "shares_outstanding",
        "leverage_factor",
        "isin",
        "toss_master_updated_at",
    ),
    "public.upbit_symbol_universe": (
        "market",
        "quote_currency",
        "base_currency",
        "korean_name",
        "english_name",
        "market_warning",
        "market_event",
        "market_event_observed_at",
        "is_active",
    ),
}
UPDATE_COLUMNS = {
    "public.kr_symbol_trading_flags": (
        "state",
        "raw_code",
        "reason_code",
        "effective_date",
        "source",
        "observed_at",
        "updated_at",
    ),
    "public.kr_symbol_universe": (
        "name",
        "exchange",
        "nxt_eligible",
        "is_active",
        "updated_at",
    ),
    "public.us_symbol_universe": (
        "exchange",
        "name_kr",
        "name_en",
        "is_active",
        "updated_at",
    ),
    "public.upbit_symbol_universe": (
        "quote_currency",
        "base_currency",
        "korean_name",
        "english_name",
        "market_warning",
        "market_event",
        "market_event_observed_at",
        "is_active",
        "updated_at",
    ),
}


def _table_statement(verb: str, direction: str, privilege: str, table: str) -> str:
    return f"""
        IF pg_catalog.to_regclass('{table}') IS NOT NULL THEN
            {verb} {privilege} ON TABLE {table} {direction} {WRITER};
        ELSIF current_user = 'at_migration_owner' AND '{verb}' = 'GRANT' THEN
            RAISE EXCEPTION 'Missing market-data writer grant object {table}';
        END IF;
    """


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    statements = [
        _table_statement(verb, direction, f"SELECT ({', '.join(columns)})", table)
        for table, columns in SELECT_COLUMNS.items()
    ]
    statements.extend(
        _table_statement(verb, direction, f"INSERT ({', '.join(columns)})", table)
        for table, columns in INSERT_COLUMNS.items()
    )
    statements.extend(
        _table_statement(verb, direction, f"UPDATE ({', '.join(columns)})", table)
        for table, columns in UPDATE_COLUMNS.items()
    )

    group_check = (
        f"EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}')"
    )
    if grant:
        group_check += (
            f" AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles "
            f"WHERE rolname = '{WRITER_LOGIN}')"
        )
        absent_message = (
            "Market-data grants skipped: writer grant group or login is absent"
        )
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
