"""hk 9610: grant Factortrail reader access to mock and freshness evidence."""

# expand-contract: contract-step 9610

from alembic import op

revision = "20261221_hk9610_mock_grants"
down_revision = "20261221_hk9607_notice_grants"
branch_labels = None
depends_on = None

ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"
TABLES = (
    "review.mock_strategy_orders",
    "review.zone_ladder_mock_candidates",
    "public.krx_official_daily_market_completions",
)


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    statements = "\n".join(
        f"""
        IF pg_catalog.to_regclass('{table}') IS NOT NULL THEN
            {verb} SELECT ON TABLE {table} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing Factortrail reader object {table}';
        END IF;
        """
        for table in TABLES
    )
    body = (
        f"""
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
        ) AND EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'
        ) THEN
            {statements}
        ELSE
            RAISE WARNING 'Factortrail reader grants skipped: group or login is absent';
        END IF;
        """
        if grant
        else f"""
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
        ) THEN
            {statements}
        END IF;
        """
    )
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
