"""hk 8910: Factortrail 보드 차트 입력 표에 읽기 권한을 부여한다."""

# expand-contract: contract-step 8910
from alembic import op

revision = "20261213_hk8910_ft_chart_grants"
down_revision = "20261213_hk8897_barlab_reader"
branch_labels = None
depends_on = None

ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"

TABLES = (
    "public.crypto_candles_1d",
    "public.upbit_minute_collection_coverage",
    "research.kr_auction_minute_revisions",
)


def _statements(verb: str, direction: str, grant: bool) -> str:
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} SELECT ON TABLE {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing Factortrail reader object {name}';
        END IF;
        """
        for name in TABLES
    )


def _acl(*, grant: bool) -> None:
    if grant:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'
            ) THEN
                {_statements("GRANT", "TO", True)}
            ELSE
                RAISE WARNING 'Factortrail chart grants skipped: group or login is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {_statements("REVOKE", "FROM", False)}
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
