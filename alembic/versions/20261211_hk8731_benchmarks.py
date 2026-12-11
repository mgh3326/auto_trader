"""Add immutable public benchmark captures (hk 8731)."""

# expand-contract: contract-step 8731
from alembic import op

revision = "20261211_hk8731_benchmarks"
down_revision = "20261211_hk8738_daily_indicators"
branch_labels = None
depends_on = None

_TABLES = ("public.benchmark_runs", "public.benchmark_rows")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.benchmark_runs (
            run_id uuid PRIMARY KEY,
            publication_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
            provider text NOT NULL CHECK (provider IN (
                'quantus_signals', 'quantus_screener', 'tradingview_screener'
            )),
            preset_or_signal_id text NOT NULL,
            requested_date date NOT NULL,
            session_date date,
            fetched_at timestamptz NOT NULL,
            source_parameters jsonb NOT NULL CHECK (jsonb_typeof(source_parameters) = 'object'),
            session_evidence jsonb NOT NULL CHECK (jsonb_typeof(session_evidence) = 'object'),
            status text NOT NULL CHECK (status IN ('complete', 'partial', 'failed', 'session_mismatch')),
            failure_reason text,
            total integer CHECK (total >= 0),
            observed integer NOT NULL CHECK (observed >= 0 AND (total IS NULL OR observed <= total)),
            truncated boolean NOT NULL,
            CHECK ((status IN ('failed', 'session_mismatch')) = (failure_reason IS NOT NULL)),
            CHECK (status NOT IN ('failed', 'session_mismatch') OR (observed = 0 AND total IS NULL AND NOT truncated)),
            CHECK (status <> 'complete' OR (NOT truncated AND total IS NOT NULL AND observed = total))
        )
    """)
    op.execute("""
        CREATE INDEX ix_benchmark_runs_lookup ON public.benchmark_runs
        (provider, preset_or_signal_id, requested_date, fetched_at DESC, run_id DESC)
    """)
    op.execute("""
        CREATE TABLE public.benchmark_rows (
            run_id uuid NOT NULL REFERENCES public.benchmark_runs(run_id),
            rank integer CHECK (rank > 0),
            venue text NOT NULL,
            symbol text NOT NULL,
            raw_code text NOT NULL,
            "values" jsonb NOT NULL CHECK (jsonb_typeof("values") = 'object'),
            PRIMARY KEY (run_id, venue, symbol),
            UNIQUE (run_id, rank)
        )
    """)
    op.execute("""
        CREATE FUNCTION public.benchmark_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'benchmark records are append-only'
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    for table in _TABLES:
        name = table.split(".")[1]
        op.execute(
            f"CREATE TRIGGER trg_{name}_immutable "
            f"BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW "
            "EXECUTE FUNCTION public.benchmark_reject_mutation()"
        )
        op.execute(
            f"CREATE TRIGGER trg_{name}_no_truncate "
            f"BEFORE TRUNCATE ON {table} FOR EACH STATEMENT "
            "EXECUTE FUNCTION public.benchmark_reject_mutation()"
        )
    op.execute("""
        CREATE FUNCTION public.benchmark_check_publication() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_TABLE_NAME = 'benchmark_runs' THEN
                NEW.publication_xid := pg_current_xact_id();
            ELSIF NOT EXISTS (
                SELECT FROM public.benchmark_runs
                WHERE run_id = NEW.run_id AND publication_xid = pg_current_xact_id()
            ) THEN
                RAISE EXCEPTION 'benchmark rows require their run publication transaction'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    for table in _TABLES:
        name = table.split(".")[1]
        op.execute(
            f"CREATE TRIGGER trg_{name}_publication BEFORE INSERT ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION public.benchmark_check_publication()"
        )
    op.execute("""
        CREATE FUNCTION public.benchmark_check_row_count() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE expected_count integer;
        BEGIN
            SELECT observed INTO expected_count FROM public.benchmark_runs WHERE run_id = NEW.run_id;
            IF expected_count <> (SELECT count(*) FROM public.benchmark_rows WHERE run_id = NEW.run_id) THEN
                RAISE EXCEPTION 'benchmark row count does not match the published run'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    for table in _TABLES:
        name = table.split(".")[1]
        op.execute(
            f"CREATE CONSTRAINT TRIGGER trg_{name}_row_count "
            f"AFTER INSERT ON {table} DEFERRABLE INITIALLY DEFERRED "
            "FOR EACH ROW EXECUTE FUNCTION public.benchmark_check_row_count()"
        )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON public.benchmark_runs, public.benchmark_rows TO at_app;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_factortrail_reader') THEN
                GRANT SELECT ON public.benchmark_runs, public.benchmark_rows TO at_factortrail_reader;
            END IF;
        END;
        $$
    """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE public.benchmark_runs, public.benchmark_rows IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM public.benchmark_runs) THEN
                RAISE EXCEPTION 'public.benchmark_runs contains records';
            END IF;
        END;
        $$
    """)
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP FUNCTION public.benchmark_check_row_count()")
    op.execute("DROP FUNCTION public.benchmark_check_publication()")
    op.execute("DROP FUNCTION public.benchmark_reject_mutation()")
