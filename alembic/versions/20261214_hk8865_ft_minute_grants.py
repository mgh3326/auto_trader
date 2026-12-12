"""hk 8865: grant Factortrail read access to public minute stores."""

# expand-contract: contract-step 8865
from alembic import op

revision = "20261214_hk8865_ft_minute_grants"
down_revision = "20261214_hk8857_writer_rcpt"
branch_labels = None
depends_on = None

ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"

TABLES = (
    "public.kr_candles_1m",
    "public.us_candles_1m",
    "public.kr_candles_1m_evidence",
    "public.us_candles_1m_evidence",
    "public.kr_candles_5m",
    "public.kr_candles_15m",
    "public.kr_candles_30m",
    "public.kr_candles_1h",
    "public.us_candles_5m",
    "public.us_candles_15m",
    "public.us_candles_30m",
    "public.us_candles_1h",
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
                RAISE WARNING 'Factortrail minute grants skipped: group or login is absent';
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
