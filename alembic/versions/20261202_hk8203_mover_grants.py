"""hk 8203: let the Factortrail board reader see the movers and daily closes.

Adds SELECT on six source tables to the ``at_factortrail_reader`` group that
hk 7788 created: the intraday mover tables, the KR/US daily closes, the KRX
official daily table and the symbol sector map. Grants are conditional the same
way as hk 7788: applied only when both the group and ``factortrail_board_login``
exist, otherwise a warning and nothing is granted. The grant is SELECT only on
the explicit list below, with no write, sequence, schema or future-table grant.
The schema USAGE the group needs comes from hk 7788.
"""

# expand-contract: contract-step 8203
from alembic import op

revision = "20261202_hk8203_mover_grants"
down_revision = "20261202_hk8063_reduce_intent"
branch_labels = None
depends_on = None

ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"

TABLES = (
    "public.invest_momentum_event_snapshots",
    "public.invest_momentum_event_runs",
    "public.kr_candles_1d",
    "public.krx_official_daily",
    "public.us_candles_1d",
    "public.symbol_sectors",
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
                RAISE WARNING 'Factortrail mover grants skipped: group or login is absent';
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
