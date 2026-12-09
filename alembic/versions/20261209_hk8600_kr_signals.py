"""Add append-only KR confirmed-signal definition, run and event tables (hk 8600)."""

# expand-contract: contract-step 8600

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261209_hk8600_kr_signals"
down_revision: str | None = "20261209_hk8577_draft_skipped"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DEFINITIONS = "research.kr_signal_definitions"
_RUNS = "research.kr_signal_runs"
_EVENTS = "research.kr_signal_events"
_TABLES = (_DEFINITIONS, _RUNS, _EVENTS)
READER_ROLE = "at_factortrail_reader"
READER_LOGIN = "factortrail_board_login"

_CREATE_DEFINITIONS = f"""
CREATE TABLE {_DEFINITIONS} (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL CHECK (name IN ('high52', 'vol', 'rs')),
    version TEXT NOT NULL CHECK (version ~ '^v[0-9]+$'),
    params JSONB NOT NULL,
    params_sha256 TEXT NOT NULL CHECK (params_sha256 ~ '^[0-9a-f]{{64}}$'),
    basis TEXT NOT NULL CHECK (basis IN ('inferred', 'specified')),
    inference JSONB NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_kr_signal_definitions UNIQUE (name, version)
)
"""

_CREATE_RUNS = f"""
CREATE TABLE {_RUNS} (
    id BIGSERIAL PRIMARY KEY,
    session_date DATE NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL,
    input_basis_at TIMESTAMPTZ,
    last_good_receipt_at TIMESTAMPTZ,
    definition_versions JSONB NOT NULL
        CHECK (jsonb_typeof(definition_versions) = 'object'),
    backfilled BOOLEAN NOT NULL,
    universe_basis TEXT NOT NULL CHECK (btrim(universe_basis) <> ''),
    counts JSONB NOT NULL CHECK (jsonb_typeof(counts) = 'object'),
    undeterminable JSONB NOT NULL CHECK (jsonb_typeof(undeterminable) = 'object'),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""

_CREATE_EVENTS = f"""
CREATE TABLE {_EVENTS} (
    id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES {_RUNS} (id),
    session_date DATE NOT NULL,
    symbol TEXT NOT NULL CHECK (symbol ~ '^[0-9A-Z]{{6}}$'),
    signal TEXT NOT NULL CHECK (signal IN ('high52', 'vol', 'rs')),
    stage TEXT NOT NULL,
    definition_version TEXT NOT NULL,
    signal_values JSONB NOT NULL CHECK (jsonb_typeof(signal_values) = 'object'),
    first_captured_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT fk_kr_signal_events_definition
        FOREIGN KEY (signal, definition_version)
        REFERENCES {_DEFINITIONS} (name, version),
    CONSTRAINT uq_kr_signal_events
        UNIQUE (session_date, signal, definition_version, symbol, stage),
    CONSTRAINT ck_kr_signal_events_stage CHECK (
        (signal = 'high52' AND stage IN ('near', 'breakout'))
        OR (signal = 'vol' AND stage IN ('surge', 'breakout'))
        OR (signal = 'rs' AND stage = 'leader')
    )
)
"""

_CREATE_INDEX = f"""
CREATE INDEX ix_kr_signal_events_session
    ON {_EVENTS} (session_date, signal, stage, symbol)
"""

_CREATE_RUN_INDEX = f"""
CREATE INDEX ix_kr_signal_runs_session ON {_RUNS} (session_date, computed_at DESC)
"""


def _guard_ddl() -> tuple[str, ...]:
    """Insert-only guard: one function, then per-table row and truncate triggers."""
    statements = [
        """CREATE OR REPLACE FUNCTION research.kr_signals_reject_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END
        $$"""
    ]
    for table in _TABLES:
        name = table.split(".", 1)[1]
        statements.append(f"DROP TRIGGER IF EXISTS trg_{name}_insert_only ON {table}")
        statements.append(
            f"CREATE TRIGGER trg_{name}_insert_only BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION research.kr_signals_reject_mutation()"
        )
        statements.append(f"DROP TRIGGER IF EXISTS trg_{name}_no_truncate ON {table}")
        statements.append(
            f"CREATE TRIGGER trg_{name}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION research.kr_signals_reject_mutation()"
        )
    return tuple(statements)


GUARD_DDL: tuple[str, ...] = _guard_ddl()

#: at_app may read and append; it is never granted UPDATE or DELETE.
APP_GRANT_DDL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
        GRANT SELECT, INSERT ON research.kr_signal_definitions,
            research.kr_signal_runs, research.kr_signal_events TO at_app;
        GRANT USAGE, SELECT ON SEQUENCE research.kr_signal_definitions_id_seq,
            research.kr_signal_runs_id_seq,
            research.kr_signal_events_id_seq TO at_app;
    END IF;
END $$
"""

#: The Factortrail board reader gets SELECT on an explicit table list (hk 7788),
#: only when both the group role and its login exist, like hk 8203.
READER_GRANT_DDL = f"""
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_ROLE}'
    ) AND EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_LOGIN}'
    ) THEN
        GRANT SELECT ON TABLE research.kr_signal_definitions,
            research.kr_signal_runs, research.kr_signal_events TO {READER_ROLE};
    ELSE
        RAISE WARNING 'KR signal reader grants skipped: group or login is absent';
    END IF;
END $$
"""

READER_REVOKE_DDL = f"""
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_ROLE}'
    ) THEN
        REVOKE SELECT ON TABLE research.kr_signal_definitions,
            research.kr_signal_runs, research.kr_signal_events FROM {READER_ROLE};
    END IF;
END $$
"""


def upgrade() -> None:
    # expand-contract: contract-step 8600
    op.execute(_CREATE_DEFINITIONS)
    # expand-contract: contract-step 8600
    op.execute(_CREATE_RUNS)
    # expand-contract: contract-step 8600
    op.execute(_CREATE_EVENTS)
    # expand-contract: contract-step 8600
    op.execute(_CREATE_INDEX)
    # expand-contract: contract-step 8600
    op.execute(_CREATE_RUN_INDEX)
    for statement in GUARD_DDL:
        # expand-contract: contract-step 8600
        op.execute(statement)
    # expand-contract: contract-step 8600
    op.execute(APP_GRANT_DDL)
    # expand-contract: contract-step 8600
    op.execute(READER_GRANT_DDL)


def downgrade() -> None:
    connection = op.get_bind()
    for table in reversed(_TABLES):
        connection.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
        count = connection.execute(
            sa.text(f"SELECT count(*) FROM {table}")
        ).scalar_one()
        if count:
            raise RuntimeError(f"refusing to downgrade: {table} contains records")
    # expand-contract: contract-step 8600
    op.execute(READER_REVOKE_DDL)
    # expand-contract: contract-step 8600
    op.execute(f"DROP TABLE {_EVENTS}")
    # expand-contract: contract-step 8600
    op.execute(f"DROP TABLE {_RUNS}")
    # expand-contract: contract-step 8600
    op.execute(f"DROP TABLE {_DEFINITIONS}")
    # expand-contract: contract-step 8600
    op.execute("DROP FUNCTION research.kr_signals_reject_mutation()")
