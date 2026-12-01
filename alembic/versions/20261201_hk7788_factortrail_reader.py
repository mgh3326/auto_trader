"""Grant Factortrail's live board read-only access to its source tables."""

# expand-contract: contract-step 7788
from alembic import op

revision = "20261201_hk7788_ft_reader"
down_revision = "20261201_hk7715_market_events"
branch_labels = None
depends_on = None

ROLE = "at_factortrail_reader"

TABLES = (
    "review.candidate_scoring_runs",
    "research.kr_candles_1m",
    "research.us_candles_1m",
    "public.crypto_candles_1m",
    "public.market_events",
    "public.market_event_values",
    "public.kr_symbol_universe",
    "public.us_symbol_universe",
    "public.upbit_symbol_universe",
)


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
                RAISE WARNING 'Factortrail reader grants skipped: {ROLE} is absent';
            END IF;
        END IF;
        """
        if grant
        else ""
    )
    statements = "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} SELECT ON TABLE {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing Factortrail reader object {name}';
        END IF;
        """
        for name in TABLES
    )
    op.execute(f"""
        DO $$
        BEGIN
            {bootstrap}
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {verb} USAGE ON SCHEMA public, research, review {direction} {ROLE};
                {statements}
            END IF;
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
