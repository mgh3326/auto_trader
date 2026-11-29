"""hk 7246: append-only Upbit squeeze forward shadow observations.

Revision ID: 20261129_hk7246_squeeze
Revises: 20261129_hk7095_daily_rcpt
Create Date: 2026-11-29

The bar table records every observed closed 15m state. A separate outcome row
is appended once an event's following 60 minutes are observable. Both tables
are insert-only and contain research evidence, not orders or fills.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261129_hk7246_squeeze"
down_revision: str | Sequence[str] | None = "20261129_hk7095_daily_rcpt"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BARS = "research.upbit_squeeze_shadow_bars"
OUTCOMES = "research.upbit_squeeze_shadow_outcomes"


def _append_only(table: str, stem: str) -> None:
    op.execute(
        f"""
        CREATE FUNCTION research.{stem}_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '{table} is append-only'
                USING ERRCODE = 'restrict_violation';
        END
        $$
        """
    )
    op.execute(
        f"CREATE TRIGGER {stem}_reject_update_delete BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION research.{stem}_reject_mutation()"
    )
    op.execute(
        f"CREATE TRIGGER {stem}_reject_truncate BEFORE TRUNCATE ON {table} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION research.{stem}_reject_mutation()"
    )


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS research")
    op.execute(
        f"""
        CREATE TABLE {BARS} (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            market TEXT NOT NULL,
            exploratory BOOLEAN NOT NULL,
            bar_open_at TIMESTAMPTZ NOT NULL,
            bar_close_at TIMESTAMPTZ NOT NULL,
            first_received_at TIMESTAMPTZ NOT NULL,
            state TEXT NOT NULL,
            unknown_reason TEXT,
            bb_lower NUMERIC,
            bb_upper NUMERIC,
            kc_lower NUMERIC,
            kc_upper NUMERIC,
            is_release BOOLEAN NOT NULL,
            prior_realized_variance NUMERIC,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_research_upbit_squeeze_shadow_bars_market_open
                UNIQUE (market, bar_open_at),
            CONSTRAINT ck_research_upbit_squeeze_shadow_bars_market
                CHECK (market IN ('KRW-BTC', 'KRW-ETH', 'KRW-XRP')),
            CONSTRAINT ck_research_upbit_squeeze_shadow_bars_exploratory
                CHECK (exploratory = (market <> 'KRW-BTC')),
            CONSTRAINT ck_research_upbit_squeeze_shadow_bars_clock
                CHECK (
                    EXTRACT(EPOCH FROM bar_close_at - bar_open_at) = 900
                    AND MOD(EXTRACT(EPOCH FROM bar_open_at), 900) = 0
                    AND first_received_at >= bar_close_at
                ),
            CONSTRAINT ck_research_upbit_squeeze_shadow_bars_state
                CHECK (state IN ('ON', 'OFF', 'UNKNOWN')),
            CONSTRAINT ck_research_upbit_squeeze_shadow_bars_unknown
                CHECK ((state = 'UNKNOWN') = (unknown_reason IS NOT NULL)),
            CONSTRAINT ck_research_upbit_squeeze_shadow_bars_bands
                CHECK (
                    state = 'UNKNOWN'
                    OR num_nulls(bb_lower, bb_upper, kc_lower, kc_upper) = 0
                ),
            CONSTRAINT ck_research_upbit_squeeze_shadow_bars_release
                CHECK (NOT is_release OR state = 'OFF'),
            CONSTRAINT ck_research_upbit_squeeze_shadow_bars_prior_rv
                CHECK (prior_realized_variance IS NULL OR prior_realized_variance >= 0)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE {OUTCOMES} (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            market TEXT NOT NULL,
            bar_open_at TIMESTAMPTZ NOT NULL,
            computed_at TIMESTAMPTZ NOT NULL,
            realized_variance NUMERIC,
            missing_reason TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_research_upbit_squeeze_shadow_outcomes_bar
                UNIQUE (market, bar_open_at),
            CONSTRAINT fk_research_upbit_squeeze_shadow_outcomes_bar
                FOREIGN KEY (market, bar_open_at)
                REFERENCES {BARS} (market, bar_open_at),
            CONSTRAINT ck_research_upbit_squeeze_shadow_outcomes_after_horizon
                CHECK (computed_at >= bar_open_at + interval '75 minutes'),
            CONSTRAINT ck_research_upbit_squeeze_shadow_outcomes_result
                CHECK (
                    (realized_variance IS NOT NULL AND realized_variance >= 0 AND missing_reason IS NULL)
                    OR (realized_variance IS NULL AND missing_reason = 'missing_minutes')
                )
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_research_upbit_squeeze_shadow_bars_release "
        f"ON {BARS} (market, bar_close_at) WHERE is_release"
    )
    _append_only(BARS, "upbit_squeeze_shadow_bars")
    _append_only(OUTCOMES, "upbit_squeeze_shadow_outcomes")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT USAGE ON SCHEMA research TO at_app;
                GRANT SELECT, INSERT ON {BARS} TO at_app;
                GRANT SELECT, INSERT ON {OUTCOMES} TO at_app;
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    op.execute(f"LOCK TABLE {BARS}, {OUTCOMES} IN ACCESS EXCLUSIVE MODE")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {OUTCOMES} LIMIT 1)
               OR EXISTS (SELECT 1 FROM {BARS} LIMIT 1) THEN
                RAISE EXCEPTION 'cannot drop Upbit squeeze forward evidence: rows exist'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END
        $$
        """
    )
    op.execute(f"DROP TABLE {OUTCOMES}")
    op.execute(f"DROP TABLE {BARS}")
    op.execute("DROP FUNCTION research.upbit_squeeze_shadow_outcomes_reject_mutation()")
    op.execute("DROP FUNCTION research.upbit_squeeze_shadow_bars_reject_mutation()")
