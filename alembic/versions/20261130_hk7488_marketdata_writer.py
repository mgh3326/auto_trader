"""Grant Fillwire insert-only access to stored chart data."""

# expand-contract: contract-step 7488
from alembic import op

revision = "20261130_hk7488_marketdata_writer"
down_revision = "20261130_hk7456_us_day_shadow"
branch_labels = None
depends_on = None

ROLE = "at_marketdata_writer"

INSERTABLE_CHART_TABLES = (
    "public.crypto_candles_1d",
    "public.crypto_candles_1m",
    "public.kr_candles_1d",
    "public.kr_candles_1m",
    "public.us_candles_1d",
    "public.us_candles_1m",
    "research.kr_auction_minute_revisions",
    "research.kr_candles_1m",
    "research.kr_candles_1m_toss",
    "research.kr_futures_candles_1m",
    "research.us_candles_1m",
)

LOOKUP_TABLES = (
    "public.kr_symbol_universe",
    "public.operator_watchlist_current",
    "public.upbit_symbol_universe",
    "public.us_symbol_universe",
)

DAILY_REVISION_TABLES = (
    "public.crypto_candles_1d_revisions",
    "public.kr_candles_1d_revisions",
    "public.us_candles_1d_revisions",
)
CHART_TABLES = INSERTABLE_CHART_TABLES + DAILY_REVISION_TABLES


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    bootstrap = (
        f"""
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
        ) THEN
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = current_user AND (rolsuper OR rolcreaterole)
            ) THEN
                CREATE ROLE {ROLE} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
                    NOREPLICATION NOBYPASSRLS;
            ELSIF current_user = 'at_migration_owner' THEN
                RAISE EXCEPTION 'Bootstrap {ROLE} before running this migration';
            ELSE
                RAISE WARNING 'Market-data grants skipped: {ROLE} is absent';
            END IF;
        END IF;
    """
        if grant
        else ""
    )
    # Scratch DBs in CI may be stamped past migrations for pre-existing tables.
    # In the split production role, a missing chart object must fail loudly.
    grants = (
        (
            "TABLE",
            "SELECT, INSERT",
            INSERTABLE_CHART_TABLES + ("public.crypto_instruments",),
        ),
        ("TABLE", "SELECT", LOOKUP_TABLES + DAILY_REVISION_TABLES),
        ("SEQUENCE", "USAGE", ("public.crypto_instruments_id_seq",)),
    )
    statements = "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} {privileges} ON {kind} {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing market-data object {name}';
        END IF;
        """
        for kind, privileges, names in grants
        for name in names
    )
    op.execute(f"""
        DO $$
        BEGIN
            {bootstrap}
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {verb} USAGE ON SCHEMA public, research {direction} {ROLE};
                {statements}
            END IF;
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
