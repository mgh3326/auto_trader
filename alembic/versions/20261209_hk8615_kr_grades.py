"""Append-only KR grading runs and rows (hk 8615)."""

# expand-contract: contract-step 8615
from sqlalchemy import text

from alembic import op

revision = "20261209_hk8615_kr_grades"
down_revision = "20261209_hk8600_kr_signals"
branch_labels = None
depends_on = None

_TABLES = ("research.kr_grade_runs", "research.kr_grade_rows")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE research.kr_grade_runs (
            id uuid PRIMARY KEY,
            publication_xid xid8 NOT NULL,
            definition_version integer NOT NULL CHECK (definition_version > 0),
            session_date date NOT NULL,
            computed_at timestamptz NOT NULL,
            cutoff timestamptz NOT NULL CHECK (cutoff <= computed_at),
            input_basis jsonb NOT NULL CHECK (jsonb_typeof(input_basis) = 'object'),
            row_count integer NOT NULL CHECK (row_count > 0)
        )
    """)
    op.execute("""
        CREATE INDEX ix_kr_grade_runs_session ON research.kr_grade_runs
        (session_date, computed_at DESC, id DESC)
    """)
    op.execute("""
        CREATE TABLE research.kr_grade_rows (
            run_id uuid NOT NULL REFERENCES research.kr_grade_runs(id),
            symbol varchar(6) NOT NULL CHECK (symbol ~ '^[0-9A-Z]{6}$'),
            ordinal integer NOT NULL CHECK (ordinal > 0),
            sector text,
            points jsonb NOT NULL CHECK (jsonb_typeof(points) = 'object'),
            letters jsonb NOT NULL CHECK (jsonb_typeof(letters) = 'object'),
            missing_inputs jsonb NOT NULL CHECK (jsonb_typeof(missing_inputs) = 'object'),
            reasons jsonb NOT NULL CHECK (jsonb_typeof(reasons) = 'object'),
            PRIMARY KEY (run_id, symbol),
            UNIQUE (run_id, ordinal)
        )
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
        CREATE TRIGGER trg_kr_grade_runs_publication_xid
        BEFORE INSERT ON research.kr_grade_runs
        FOR EACH ROW EXECUTE FUNCTION research.kr_screener_set_publication_xid()
    """)
    op.execute("""
        CREATE FUNCTION research.kr_grade_guard_child_insert() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            declared_count integer;
        BEGIN
            SELECT row_count INTO declared_count FROM research.kr_grade_runs
            WHERE id = NEW.run_id AND publication_xid = pg_current_xact_id();
            IF NOT FOUND THEN
                RAISE EXCEPTION 'KR grade rows require their run publication transaction'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NEW.ordinal > declared_count THEN
                RAISE EXCEPTION 'KR grade row ordinal exceeds the declared count'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_kr_grade_rows_publication_xid
        BEFORE INSERT ON research.kr_grade_rows
        FOR EACH ROW EXECUTE FUNCTION research.kr_grade_guard_child_insert()
    """)
    op.execute("""
        CREATE FUNCTION research.kr_grade_check_row_count() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF (SELECT count(*) FROM research.kr_grade_rows WHERE run_id = NEW.id) <> NEW.row_count THEN
                RAISE EXCEPTION 'KR grade row count does not match the published run'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_kr_grade_runs_row_count
        AFTER INSERT ON research.kr_grade_runs DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION research.kr_grade_check_row_count()
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON research.kr_grade_runs, research.kr_grade_rows TO at_app;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_factortrail_reader') THEN
                GRANT SELECT ON research.kr_grade_runs, research.kr_grade_rows TO at_factortrail_reader;
            END IF;
        END;
        $$
    """)


def downgrade() -> None:
    # Lock both relations to prevent an insert between the emptiness check and DROP.
    op.execute(
        "LOCK TABLE research.kr_grade_runs, research.kr_grade_rows IN ACCESS EXCLUSIVE MODE"
    )
    connection = op.get_bind()
    for table in _TABLES:
        if connection.execute(
            text(f"SELECT EXISTS (SELECT FROM {table})")
        ).scalar_one():
            raise RuntimeError(f"{table} contains records")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP FUNCTION research.kr_grade_check_row_count()")
    op.execute("DROP FUNCTION research.kr_grade_guard_child_insert()")
