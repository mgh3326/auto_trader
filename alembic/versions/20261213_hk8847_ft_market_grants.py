"""hk 8847: let the Factortrail board reader see the market-context tables.

Adds SELECT on twelve source tables to the ``at_factortrail_reader`` group that
hk 7788 created: crypto insight snapshots, the KR investor-net and intraday
investor tables with their revisions, KR program trading, KR short/credit daily,
the investor flow snapshots and the KOFIA FreeSIS daily tables. Grants are
conditional the same way as hk 7788 and hk 8203: applied only when both the
group and ``factortrail_board_login`` exist, otherwise a warning and nothing is
granted. The grant is SELECT only on the explicit list below, with no write,
sequence, schema or future-table grant. The schema USAGE the group needs comes
from hk 7788.
"""

# expand-contract: contract-step 8847
from alembic import op

revision = "20261213_hk8847_ft_market_grants"
down_revision = "20261212_hk8793_binance_demo"
branch_labels = None
depends_on = None

ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"

TABLES = (
    "public.crypto_insight_snapshots",
    "public.kr_market_investor_net",
    "public.kr_market_investor_net_revisions",
    "public.kr_market_investor_intraday",
    "public.kr_program_trading_observations",
    "public.kr_short_selling_daily",
    "public.kr_securities_lending_daily",
    "public.kr_credit_trades_daily",
    "public.investor_flow_snapshots",
    "public.kofia_market_funds_daily",
    "public.kofia_credit_balance_daily",
    "public.kofia_securities_lending_daily",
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
                RAISE WARNING 'Factortrail market grants skipped: group or login is absent';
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
