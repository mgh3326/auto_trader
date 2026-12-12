"""Add append-only Upbit KRW confirmed-signal definition, run and event tables (hk 8773)."""

# expand-contract: contract-step 8773

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261212_hk8773_coin_signals"
down_revision: str | None = "20261211_hk8730_fin_data"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DEFINITIONS = "research.coin_signal_definitions"
_RUNS = "research.coin_signal_runs"
_EVENTS = "research.coin_signal_events"
_TABLES = (_DEFINITIONS, _RUNS, _EVENTS)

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
    CONSTRAINT uq_coin_signal_definitions UNIQUE (name, version)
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
    symbol TEXT NOT NULL CHECK (symbol ~ '^KRW-[0-9A-Z]+$'),
    signal TEXT NOT NULL CHECK (signal IN ('high52', 'vol', 'rs')),
    stage TEXT NOT NULL,
    definition_version TEXT NOT NULL,
    signal_values JSONB NOT NULL CHECK (jsonb_typeof(signal_values) = 'object'),
    first_captured_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT fk_coin_signal_events_definition
        FOREIGN KEY (signal, definition_version)
        REFERENCES {_DEFINITIONS} (name, version),
    CONSTRAINT uq_coin_signal_events
        UNIQUE (session_date, signal, definition_version, symbol, stage),
    CONSTRAINT ck_coin_signal_events_stage CHECK (
        (signal = 'high52' AND stage IN ('near', 'breakout'))
        OR (signal = 'vol' AND stage IN ('surge', 'breakout'))
        OR (signal = 'rs' AND stage = 'leader')
    )
)
"""

_CREATE_INDEX = f"""
CREATE INDEX ix_coin_signal_events_session
    ON {_EVENTS} (session_date, signal, stage, symbol)
"""

_CREATE_RUN_INDEX = f"""
CREATE INDEX ix_coin_signal_runs_session ON {_RUNS} (session_date, computed_at DESC)
"""


#: at_app may read and append; it is never granted UPDATE or DELETE.
APP_GRANT_DDL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_app') THEN
        GRANT SELECT, INSERT ON research.coin_signal_definitions,
            research.coin_signal_runs, research.coin_signal_events TO at_app;
        GRANT USAGE, SELECT ON SEQUENCE research.coin_signal_definitions_id_seq,
            research.coin_signal_runs_id_seq,
            research.coin_signal_events_id_seq TO at_app;
    END IF;
END $$
"""


def _benchmark_providers(*, coin: bool) -> None:
    toss = ", 'toss_screener'" if coin else ""
    # expand-contract: contract-step 8773
    op.execute(
        "ALTER TABLE public.benchmark_runs DROP CONSTRAINT benchmark_runs_provider_check"
    )
    # expand-contract: contract-step 8773
    op.execute(f"""
        ALTER TABLE public.benchmark_runs ADD CONSTRAINT benchmark_runs_provider_check
        CHECK (provider IN ('quantus_signals', 'quantus_screener', 'tradingview_screener'{toss}))
    """)


def upgrade() -> None:
    _benchmark_providers(coin=True)
    # expand-contract: contract-step 8773
    op.execute(_CREATE_DEFINITIONS)
    # expand-contract: contract-step 8773
    op.execute(_CREATE_RUNS)
    # expand-contract: contract-step 8773
    op.execute(_CREATE_EVENTS)
    # expand-contract: contract-step 8773
    op.execute(_CREATE_INDEX)
    # expand-contract: contract-step 8773
    op.execute(_CREATE_RUN_INDEX)
    for table in _TABLES:
        name = table.split(".", 1)[1]
        # expand-contract: contract-step 8773
        op.execute(
            f"CREATE TRIGGER trg_{name}_insert_only BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION research.kr_signals_reject_mutation()"
        )
        # expand-contract: contract-step 8773
        op.execute(
            f"CREATE TRIGGER trg_{name}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION research.kr_signals_reject_mutation()"
        )
    # expand-contract: contract-step 8773
    op.execute(APP_GRANT_DDL)


def downgrade() -> None:
    connection = op.get_bind()
    for table in _TABLES:
        connection.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
        count = connection.execute(
            sa.text(f"SELECT count(*) FROM {table}")
        ).scalar_one()
        if count:
            raise RuntimeError(f"refusing to downgrade: {table} contains records")
    # expand-contract: contract-step 8773
    op.execute(f"DROP TABLE {_EVENTS}")
    # expand-contract: contract-step 8773
    op.execute(f"DROP TABLE {_RUNS}")
    # expand-contract: contract-step 8773
    op.execute(f"DROP TABLE {_DEFINITIONS}")
    # expand-contract: contract-step 8773
    _benchmark_providers(coin=False)
