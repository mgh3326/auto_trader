"""hk 8897: let the barlab research reader read the stored market data.

barlab (a public research repository that runs on the desktop) reads the data the
service already keeps instead of copying it, and never writes to it. This grants
schema ``USAGE`` on ``public``, ``research`` and ``review`` and ``SELECT`` on the
explicit list of tables and views below to the ``at_barlab_reader`` group, and nothing else:
no write, sequence or future-table grant. The list holds no ledger, order,
proposal, account, journal or user table.

Grants follow hk 7788 / 8203: applied only when both the group and
``barlab_reader_login`` exist, otherwise a warning and nothing is granted. The
migration creates no role (the production runner has ``NOCREATEROLE``); see
``docs/runbooks/barlab-postgres-reader.md``.
"""

# expand-contract: contract-step 8897
from alembic import op

revision = "20261213_hk8897_barlab_reader"
down_revision = "20261213_hk8874_minute_src"
branch_labels = None
depends_on = None

ROLE = "at_barlab_reader"
LOGIN_ROLE = "barlab_reader_login"
SCHEMAS = "public, research, review"

TABLES = (
    "public.kr_candles_1d",
    "public.us_candles_1d",
    "public.crypto_candles_1d",
    "public.kr_candles_1d_revisions",
    "public.us_candles_1d_revisions",
    "public.crypto_candles_1d_revisions",
    "public.krx_official_daily",
    "public.krx_official_daily_market_completions",
    "public.kr_candles_1m",
    "public.us_candles_1m",
    # hk 8715 views: first-received values for point-in-time research.
    "public.kr_candles_1m_evidence",
    "public.us_candles_1m_evidence",
    "public.crypto_candles_1m",
    "public.crypto_instruments",
    "public.kr_symbol_universe",
    "public.us_symbol_universe",
    "public.upbit_symbol_universe",
    "public.symbol_sectors",
    "public.market_events",
    "public.market_event_values",
    "public.market_event_revisions",
    "public.kr_market_investor_net",
    "public.kr_market_investor_net_revisions",
    "public.kr_market_investor_intraday",
    "public.investor_flow_snapshots",
    "public.kr_short_selling_daily",
    "public.kr_securities_lending_daily",
    "public.kr_credit_trades_daily",
    "public.kr_program_trading_observations",
    "public.invest_momentum_event_snapshots",
    "public.daily_indicators",
    "public.kr_market_temperature",
    "public.technical_rating",
    "review.candidate_scoring_runs",
    "public.level_plan_batches",
    "public.level_plans",
    "research.kr_rsi_5m",
    "research.toss_investor_ranking_snapshots",
    "research.toss_investor_ranking_rows",
    "research.toss_sector_ranking_snapshots",
    "research.toss_sector_ranking_rows",
)


def _statements(verb: str, direction: str, grant: bool) -> str:
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} SELECT ON TABLE {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing barlab reader object {name}';
        END IF;
        """
        for name in TABLES
    )


def _acl(*, grant: bool) -> None:
    if grant:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = '{ROLE}'
                  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                       OR rolcreaterole OR rolreplication OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION '{ROLE} must be a NOLOGIN NOINHERIT unprivileged group';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'
            ) THEN
                GRANT USAGE ON SCHEMA {SCHEMAS} TO {ROLE};
                {_statements("GRANT", "TO", True)}
            ELSE
                RAISE WARNING 'barlab reader grants skipped: group or login is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {_statements("REVOKE", "FROM", False)}
                REVOKE USAGE ON SCHEMA {SCHEMAS} FROM {ROLE};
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
