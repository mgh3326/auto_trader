"""Add append-only chart-pattern runs, events and statistics (hk 9079)."""

# expand-contract: contract-step 9079
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261215_hk9079_pattern_store"
down_revision: str | None = "20261215_hk9050_barlab_input"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RUNS = "public.chart_pattern_runs"
EVENTS = "public.chart_pattern_events"
STATS = "public.chart_pattern_stats"
TABLES = (RUNS, EVENTS, STATS)
TABLE_NAMES = tuple(table.split(".", 1)[1] for table in TABLES)

KINDS = (
    "diamond_top", "diamond_bottom", "cup_handle", "inverse_cup_handle",
    "head_shoulders", "inverse_head_shoulders", "ascending_triangle",
    "descending_triangle", "symmetric_triangle", "rising_wedge",
    "falling_wedge", "rectangle", "bull_flag", "bear_flag",
    "bull_pennant", "bear_pennant", "double_top", "double_bottom",
)
_KIND_SQL = ", ".join(f"'{kind}'" for kind in KINDS)

_CREATE_RUNS = f"""
CREATE TABLE {RUNS} (
    id BIGSERIAL PRIMARY KEY,
    market TEXT NOT NULL CHECK (market IN ('kr', 'us', 'upbit', 'binance')),
    timeframe TEXT NOT NULL CHECK (timeframe IN ('1d', '4h', '1h')),
    definition_version TEXT NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    input_basis_at TIMESTAMPTZ,
    backfilled BOOLEAN NOT NULL,
    counts JSONB NOT NULL CHECK (jsonb_typeof(counts) = 'object')
)
"""

_CREATE_EVENTS = f"""
CREATE TABLE {EVENTS} (
    id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES {RUNS} (id),
    market TEXT NOT NULL CHECK (market IN ('kr', 'us', 'upbit', 'binance')),
    timeframe TEXT NOT NULL CHECK (timeframe IN ('1d', '4h', '1h')),
    symbol TEXT NOT NULL,
    venue TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ({_KIND_SQL})),
    direction TEXT NOT NULL CHECK (direction IN ('up', 'down')),
    state TEXT NOT NULL CHECK (state IN (
        'forming', 'squeeze', 'broke_up', 'broke_down', 'retest', 'failed',
        'target_reached', 'stopped'
    )),
    start_at TIMESTAMPTZ NOT NULL,
    breakout_at TIMESTAMPTZ,
    breakout_level NUMERIC,
    target NUMERIC,
    stop_tight NUMERIC,
    stop_wide NUMERIC,
    height NUMERIC,
    anchors JSONB NOT NULL CHECK (jsonb_typeof(anchors) = 'object'),
    definition_version TEXT NOT NULL,
    first_captured_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT ck_chart_pattern_event_breakout_at CHECK (
        (state IN ('forming', 'squeeze') AND breakout_at IS NULL)
        OR (state NOT IN ('forming', 'squeeze') AND breakout_at IS NOT NULL)
    ),
    CONSTRAINT uq_chart_pattern_events UNIQUE
        (market, timeframe, symbol, venue, kind, start_at, state, definition_version)
)
"""

_CREATE_STATS = f"""
CREATE TABLE {STATS} (
    id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES {RUNS} (id),
    market TEXT NOT NULL CHECK (market IN ('kr', 'us', 'upbit', 'binance')),
    timeframe TEXT NOT NULL CHECK (timeframe IN ('1d', '4h', '1h')),
    kind TEXT NOT NULL CHECK (kind IN ({_KIND_SQL})),
    direction TEXT NOT NULL CHECK (direction IN ('up', 'down')),
    definition_version TEXT NOT NULL,
    sample_count BIGINT NOT NULL CHECK (sample_count >= 0),
    positive_return_20_share NUMERIC,
    median_return_20 NUMERIC,
    baseline_median_return_20 NUMERIC,
    target_before_tight_stop_rate NUMERIC,
    target_before_wide_stop_rate NUMERIC,
    median_planned_rr_tight NUMERIC,
    median_planned_rr_wide NUMERIC,
    cost_bps NUMERIC,
    expectancy_r_tight NUMERIC,
    expectancy_r_wide NUMERIC,
    reasons JSONB NOT NULL DEFAULT '{{}}'::jsonb
        CHECK (jsonb_typeof(reasons) = 'object')
)
"""


def _guard_ddl() -> tuple[str, ...]:
    statements = [
        """CREATE OR REPLACE FUNCTION public.chart_pattern_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END
        $$"""
    ]
    for table, name in zip(TABLES, TABLE_NAMES, strict=True):
        statements.extend(
            (
                f"CREATE TRIGGER trg_{name}_insert_only BEFORE UPDATE OR DELETE ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION public.chart_pattern_reject_mutation()",
                f"CREATE TRIGGER trg_{name}_no_truncate BEFORE TRUNCATE ON {table} "
                "FOR EACH STATEMENT EXECUTE FUNCTION public.chart_pattern_reject_mutation()",
            )
        )
    return tuple(statements)


GUARD_DDL = _guard_ddl()

WRITER_ROLE = "at_barlab_writer"
WRITER_LOGIN = "barlab_writer_login"
READER_ROLE = "at_barlab_reader"
READER_LOGIN = "barlab_reader_login"
FACTORTRAIL_ROLE = "at_factortrail_reader"
FACTORTRAIL_LOGIN = "factortrail_board_login"


def _table_grants(verb: str, target: str, privileges: str, role: str) -> str:
    return "\n".join(
        f"{verb} {privileges} ON TABLE {table} {target} {role};" for table in TABLES
    )


def _sequence_grants(verb: str, target: str, role: str) -> str:
    return "\n".join(
        f"{verb} USAGE, SELECT ON SEQUENCE public.{name}_id_seq {target} {role};"
        for name in TABLE_NAMES
    )


def _role_guard(role: str) -> str:
    return f"""
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles
            WHERE rolname = '{role}'
              AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                   OR rolcreaterole OR rolreplication OR rolbypassrls)
        ) THEN
            RAISE EXCEPTION '{role} must be a NOLOGIN NOINHERIT unprivileged group';
        END IF;
    """


def _grant_ddl() -> str:
    return f"""
    DO $$
    BEGIN
        {_role_guard(WRITER_ROLE)}
        {_role_guard(READER_ROLE)}
        {_role_guard(FACTORTRAIL_ROLE)}
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER_ROLE}')
           AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER_LOGIN}') THEN
            {_table_grants('GRANT', 'TO', 'SELECT, INSERT', WRITER_ROLE)}
            {_sequence_grants('GRANT', 'TO', WRITER_ROLE)}
        ELSE
            RAISE WARNING 'chart pattern barlab writer grants skipped: group or login is absent';
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_ROLE}')
           AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_LOGIN}') THEN
            {_table_grants('GRANT', 'TO', 'SELECT', READER_ROLE)}
        ELSE
            RAISE WARNING 'chart pattern barlab reader grants skipped: group or login is absent';
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{FACTORTRAIL_ROLE}')
           AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{FACTORTRAIL_LOGIN}') THEN
            {_table_grants('GRANT', 'TO', 'SELECT', FACTORTRAIL_ROLE)}
        ELSE
            RAISE WARNING 'chart pattern factortrail reader grants skipped: group or login is absent';
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
            {_table_grants('GRANT', 'TO', 'SELECT', 'at_app')}
        ELSE
            RAISE WARNING 'chart pattern at_app grants skipped: role is absent';
        END IF;
    END $$
    """


def _revoke_ddl() -> str:
    return f"""
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER_ROLE}') THEN
            {_table_grants('REVOKE', 'FROM', 'SELECT, INSERT', WRITER_ROLE)}
            {_sequence_grants('REVOKE', 'FROM', WRITER_ROLE)}
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_ROLE}') THEN
            {_table_grants('REVOKE', 'FROM', 'SELECT', READER_ROLE)}
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{FACTORTRAIL_ROLE}') THEN
            {_table_grants('REVOKE', 'FROM', 'SELECT', FACTORTRAIL_ROLE)}
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
            {_table_grants('REVOKE', 'FROM', 'SELECT', 'at_app')}
        END IF;
    END $$
    """


def upgrade() -> None:
    for statement in (_CREATE_RUNS, _CREATE_EVENTS, _CREATE_STATS, *GUARD_DDL):
        op.execute(statement)
    op.execute(_grant_ddl())


def downgrade() -> None:
    connection = op.get_bind()
    for table in TABLES:
        connection.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
        count = connection.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one()
        if count:
            raise RuntimeError(f"refusing to downgrade: {table} contains records")
    op.execute(_revoke_ddl())
    for table in (STATS, EVENTS, RUNS):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP FUNCTION public.chart_pattern_reject_mutation()")
