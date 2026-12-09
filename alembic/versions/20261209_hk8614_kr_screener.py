"""Append-only KR preset evaluations (hk 8614)."""

# expand-contract: contract-step 8614
from sqlalchemy import text

from alembic import op

revision = "20261209_hk8614_kr_screener"
down_revision = "20261209_hk8577_draft_skipped"
branch_labels = None
depends_on = None

_TABLES = ("research.kr_screener_runs", "research.kr_screener_rows")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE research.kr_screener_runs (
            id uuid PRIMARY KEY,
            publication_xid xid8 NOT NULL,
            preset_id text NOT NULL,
            preset_version integer NOT NULL CHECK (preset_version > 0),
            session_date date NOT NULL,
            computed_at timestamptz NOT NULL,
            cutoff timestamptz NOT NULL CHECK (cutoff <= computed_at),
            input_basis jsonb NOT NULL CHECK (jsonb_typeof(input_basis) = 'object'),
            status text NOT NULL CHECK (status IN ('computed', 'not_computable')),
            checked integer NOT NULL CHECK (checked >= 0),
            passed integer NOT NULL CHECK (passed BETWEEN 0 AND checked),
            undeterminable_symbols integer NOT NULL
                CHECK (undeterminable_symbols BETWEEN 0 AND checked - passed),
            undeterminable jsonb NOT NULL CHECK (jsonb_typeof(undeterminable) = 'object'),
            missing_metrics jsonb NOT NULL CHECK (jsonb_typeof(missing_metrics) = 'array'),
            caveats jsonb NOT NULL CHECK (jsonb_typeof(caveats) = 'object'),
            CHECK ((status = 'not_computable') = (jsonb_array_length(missing_metrics) > 0)),
            CHECK (status <> 'not_computable' OR (passed = 0 AND undeterminable_symbols = checked))
        )
    """)
    op.execute("""
        CREATE INDEX ix_kr_screener_runs_preset_date ON research.kr_screener_runs
        (preset_id, session_date, computed_at DESC, id DESC)
    """)
    op.execute("""
        CREATE TABLE research.kr_screener_rows (
            run_id uuid NOT NULL REFERENCES research.kr_screener_runs(id),
            symbol varchar(6) NOT NULL CHECK (symbol ~ '^[0-9A-Z]{6}$'),
            rank integer NOT NULL CHECK (rank > 0),
            metric_values jsonb NOT NULL CHECK (jsonb_typeof(metric_values) = 'object'),
            PRIMARY KEY (run_id, symbol),
            UNIQUE (run_id, rank)
        )
    """)
    op.execute("""
        CREATE FUNCTION research.kr_screener_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'KR screener records are append-only'
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    for table in _TABLES:
        name = table.split(".")[1]
        op.execute(
            f"CREATE TRIGGER trg_{name}_insert_only BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION research.kr_screener_reject_mutation()"
        )
        op.execute(
            f"CREATE TRIGGER trg_{name}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION research.kr_screener_reject_mutation()"
        )
    op.execute("""
        CREATE FUNCTION research.kr_screener_set_publication_xid() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.publication_xid := pg_current_xact_id();
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_kr_screener_runs_publication_xid
        BEFORE INSERT ON research.kr_screener_runs
        FOR EACH ROW EXECUTE FUNCTION research.kr_screener_set_publication_xid()
    """)
    op.execute("""
        CREATE FUNCTION research.kr_screener_guard_child_insert() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            run_xid xid8;
            run_passed integer;
        BEGIN
            SELECT publication_xid, passed INTO run_xid, run_passed
            FROM research.kr_screener_runs WHERE id = NEW.run_id;
            IF run_xid IS DISTINCT FROM pg_current_xact_id() OR NEW.rank > run_passed THEN
                RAISE EXCEPTION 'KR screener ranks require their run publication transaction'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_kr_screener_rows_publication_xid
        BEFORE INSERT ON research.kr_screener_rows
        FOR EACH ROW EXECUTE FUNCTION research.kr_screener_guard_child_insert()
    """)
    op.execute("""
        CREATE FUNCTION research.kr_screener_check_rank_count() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            stored_count bigint;
            last_rank integer;
        BEGIN
            SELECT count(*), coalesce(max(rank), 0) INTO stored_count, last_rank
            FROM research.kr_screener_rows WHERE run_id = NEW.id;
            IF stored_count <> NEW.passed OR last_rank <> NEW.passed THEN
                RAISE EXCEPTION 'KR screener rank count does not match the published run'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_kr_screener_runs_rank_count
        AFTER INSERT ON research.kr_screener_runs DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION research.kr_screener_check_rank_count()
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON research.kr_screener_runs, research.kr_screener_rows TO at_app;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_factortrail_reader') THEN
                GRANT SELECT ON research.kr_screener_runs, research.kr_screener_rows TO at_factortrail_reader;
            END IF;
        END;
        $$
    """)


def downgrade() -> None:
    # Lock both relations to prevent an insert between the emptiness check and DROP.
    op.execute(
        "LOCK TABLE research.kr_screener_runs, research.kr_screener_rows IN ACCESS EXCLUSIVE MODE"
    )
    connection = op.get_bind()
    for table in _TABLES:
        if connection.execute(
            text(f"SELECT EXISTS (SELECT FROM {table})")
        ).scalar_one():
            raise RuntimeError(f"{table} contains records")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP FUNCTION research.kr_screener_check_rank_count()")
    op.execute("DROP FUNCTION research.kr_screener_guard_child_insert()")
    op.execute("DROP FUNCTION research.kr_screener_set_publication_xid()")
    op.execute("DROP FUNCTION research.kr_screener_reject_mutation()")
