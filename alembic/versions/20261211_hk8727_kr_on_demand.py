"""Move operational KR snapshots and add a durable on-demand run receipt."""

# expand-contract: contract-step 8727
from alembic import op

revision = "20261211_hk8727_kr_on_demand"
down_revision = "20261211_hk8724_market_snapshot"

_TABLES = (
    "kr_screener_runs",
    "kr_screener_rows",
    "kr_grade_runs",
    "kr_grade_rows",
    "kr_market_temperature",
    "technical_rating",
)
# These trigger bodies use qualified table references resolved at execution.
_REFERENCES = {
    "kr_screener_guard_child_insert": "kr_screener_runs",
    "kr_screener_check_rank_count": "kr_screener_rows",
    "kr_grade_guard_child_insert": "kr_grade_runs",
    "kr_grade_check_row_count": "kr_grade_rows",
}


def _move(source: str, target: str) -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {source}.{table} SET SCHEMA {target}")
    for function, table in _REFERENCES.items():
        op.execute(f"""
            DO $$
            DECLARE
                definition text := pg_get_functiondef('research.{function}()'::regprocedure);
            BEGIN
                IF strpos(definition, '{source}.{table}') = 0 THEN
                    RAISE EXCEPTION 'Unexpected trigger body for research.{function}';
                END IF;
                EXECUTE replace(definition, '{source}.{table}', '{target}.{table}');
            END;
            $$
        """)


def upgrade() -> None:
    _move("research", "public")
    for table in _TABLES:
        op.execute(f"""
            CREATE VIEW research.{table} WITH (security_invoker = true)
            AS SELECT * FROM public.{table}
        """)
    op.execute("""
        CREATE TABLE public.kr_on_demand_runs (
            id uuid PRIMARY KEY,
            run_key uuid NOT NULL,
            attempt integer NOT NULL CHECK (attempt > 0),
            producer text NOT NULL,
            definition_version text NOT NULL,
            session_date date NOT NULL,
            cutoff timestamptz,
            result jsonb CHECK (jsonb_typeof(result) = 'object'),
            UNIQUE (run_key, attempt)
        )
    """)
    moved = ", ".join(f"public.{table}" for table in _TABLES)
    legacy = ", ".join(f"research.{table}" for table in _TABLES)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON {moved}, public.kr_on_demand_runs TO at_app;
                GRANT SELECT, INSERT ON {legacy} TO at_app;
                GRANT UPDATE (result) ON public.kr_on_demand_runs TO at_app;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_factortrail_reader') THEN
                GRANT SELECT ON {moved}, {legacy}, public.kr_on_demand_runs TO at_factortrail_reader;
            END IF;
        END;
        $$
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE public.kr_on_demand_runs IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM public.kr_on_demand_runs) THEN
                RAISE EXCEPTION 'kr_on_demand_runs contains receipts';
            END IF;
        END;
        $$
    """)
    for table in _TABLES:
        op.execute(f"DROP VIEW research.{table}")
    _move("public", "research")
    op.execute("DROP TABLE public.kr_on_demand_runs")
