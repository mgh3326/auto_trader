"""Add append-only KR 200-session swing signal and outcome tables (hk 8231)."""

# expand-contract: contract-step 8231

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261204_hk8231_kr_swing"
down_revision: str | None = "20261203_hk8221_approval"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SIGNALS = "research.kr_swing_signals"
_OUTCOMES = "research.kr_swing_outcomes"
_SESSIONS = "research.kr_swing_sessions"
_ENTRIES = "research.kr_swing_entries"
_TABLES = (_SIGNALS, _OUTCOMES, _SESSIONS, _ENTRIES)

_CREATE_SIGNALS = f"""
CREATE TABLE {_SIGNALS} (
    id BIGSERIAL PRIMARY KEY,
    rule_version TEXT NOT NULL CHECK (btrim(rule_version) <> ''),
    session_date DATE NOT NULL,
    symbol TEXT NOT NULL CHECK (symbol ~ '^[0-9A-Z]{{6}}$'),
    grp TEXT NOT NULL CHECK (grp IN ('A', 'B', 'C')),
    display_only BOOLEAN NOT NULL,
    close NUMERIC NOT NULL,
    conditions JSONB NOT NULL,
    capture_time TIMESTAMPTZ NOT NULL,
    capture_source TEXT NOT NULL
        CHECK (capture_source IN ('krx_official_daily', 'kr_candles_1d')),
    first_enterable_at TIMESTAMPTZ NOT NULL,
    universe_basis TEXT NOT NULL CHECK (btrim(universe_basis) <> ''),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_kr_swing_signals UNIQUE (rule_version, session_date, symbol, grp)
)
"""

_CREATE_OUTCOMES = f"""
CREATE TABLE {_OUTCOMES} (
    id BIGSERIAL PRIMARY KEY,
    signal_id BIGINT NOT NULL REFERENCES {_SIGNALS} (id),
    kind TEXT NOT NULL CHECK (kind IN ('horizon', 'first_touch')),
    horizon INTEGER NOT NULL CHECK (horizon IN (1, 5, 20)),
    fill_status TEXT NOT NULL CHECK (fill_status IN ('filled', 'unfilled_gap')),
    entry_session DATE,
    entry_price NUMERIC,
    exit_session DATE,
    net_return NUMERIC,
    mfe NUMERIC,
    mae NUMERIC,
    touch_result TEXT CHECK (
        touch_result IN ('target', 'stop', 'none_in_window', 'unresolved', 'unfilled')
    ),
    touch_session DATE,
    evidence_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_kr_swing_outcomes UNIQUE (signal_id, kind, horizon),
    CONSTRAINT ck_kr_swing_outcomes_kind CHECK (
        (kind = 'first_touch' AND horizon = 20 AND touch_result IS NOT NULL)
        OR (kind = 'horizon' AND touch_result IS NULL)
    ),
    CONSTRAINT ck_kr_swing_outcomes_fill CHECK (
        (fill_status = 'filled') = (entry_price IS NOT NULL)
    )
)
"""


_CREATE_SESSIONS = f"""
CREATE TABLE {_SESSIONS} (
    rule_version TEXT NOT NULL CHECK (btrim(rule_version) <> ''),
    session_date DATE NOT NULL,
    group_counts JSONB NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (rule_version, session_date)
)
"""


_CREATE_ENTRIES = f"""
CREATE TABLE {_ENTRIES} (
    signal_id BIGINT PRIMARY KEY REFERENCES {_SIGNALS} (id),
    fill_status TEXT NOT NULL CHECK (fill_status IN ('filled', 'unfilled_gap')),
    entry_session DATE,
    entry_price NUMERIC,
    evidence_at TIMESTAMPTZ NOT NULL,
    decided_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_kr_swing_entries_fill CHECK (
        (fill_status = 'filled') = (entry_price IS NOT NULL)
        AND (entry_price IS NULL) = (entry_session IS NULL)
    )
)
"""


def _guard_ddl() -> tuple[str, ...]:
    """Insert-only guard: one function, then per-table row and truncate triggers."""
    statements = [
        """CREATE OR REPLACE FUNCTION research.kr_swing_reject_mutation()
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
            "FOR EACH ROW EXECUTE FUNCTION research.kr_swing_reject_mutation()"
        )
        statements.append(f"DROP TRIGGER IF EXISTS trg_{name}_no_truncate ON {table}")
        statements.append(
            f"CREATE TRIGGER trg_{name}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION research.kr_swing_reject_mutation()"
        )
    return tuple(statements)


GUARD_DDL: tuple[str, ...] = _guard_ddl()


def upgrade() -> None:
    # expand-contract: contract-step 8231
    op.execute(_CREATE_SIGNALS)
    # expand-contract: contract-step 8231
    op.execute(_CREATE_OUTCOMES)
    # expand-contract: contract-step 8231
    op.execute(_CREATE_SESSIONS)
    # expand-contract: contract-step 8231
    op.execute(_CREATE_ENTRIES)
    # expand-contract: contract-step 8231
    for statement in GUARD_DDL:
        op.execute(statement)
    # Stage-4 roles may not exist in development or CI databases, so each grant
    # is conditional. The factortrail reader needs explicit tables (hk 7788).
    # expand-contract: contract-step 8231
    op.execute(
        """DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
        GRANT SELECT, INSERT ON research.kr_swing_signals,
            research.kr_swing_outcomes, research.kr_swing_sessions,
            research.kr_swing_entries TO at_app;
        GRANT USAGE, SELECT ON SEQUENCE research.kr_swing_signals_id_seq,
            research.kr_swing_outcomes_id_seq TO at_app;
        END IF; END $$"""
    )
    # expand-contract: contract-step 8231
    op.execute(
        """DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_factortrail_reader') THEN
        GRANT SELECT ON research.kr_swing_signals, research.kr_swing_outcomes
            TO at_factortrail_reader;
        END IF; END $$"""
    )


def downgrade() -> None:
    connection = op.get_bind()
    for table in reversed(_TABLES):
        connection.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
        count = connection.execute(
            sa.text(f"SELECT count(*) FROM {table}")
        ).scalar_one()
        if count:
            raise RuntimeError(f"refusing to downgrade: {table} contains records")
    # expand-contract: contract-step 8231
    op.execute(f"DROP TABLE {_OUTCOMES}")
    # expand-contract: contract-step 8231
    op.execute(f"DROP TABLE {_ENTRIES}")
    # expand-contract: contract-step 8231
    op.execute(f"DROP TABLE {_SIGNALS}")
    # expand-contract: contract-step 8231
    op.execute(f"DROP TABLE {_SESSIONS}")
    # expand-contract: contract-step 8231

    # expand-contract: contract-step 8231
    op.execute("DROP FUNCTION research.kr_swing_reject_mutation()")
