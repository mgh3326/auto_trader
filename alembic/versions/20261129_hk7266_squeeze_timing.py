"""Add independently timed Upbit squeeze protocol receipts."""

# expand-contract: contract-step 7266

from alembic import op

revision = "20261129_hk7266_squeeze_timing"
down_revision = "20261129_hk7246_squeeze"
branch_labels = None
depends_on = None

BARS = "research.upbit_squeeze_shadow_bars"
COVERAGE = "public.upbit_minute_collection_coverage"
ACTIVATION = "research.upbit_squeeze_shadow_activation"
CLOSURE = "research.upbit_squeeze_shadow_closure"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE {COVERAGE} (
            market TEXT NOT NULL CHECK (market IN ('KRW-BTC', 'KRW-ETH', 'KRW-XRP')),
            covered_from TIMESTAMPTZ NOT NULL,
            covered_until TIMESTAMPTZ NOT NULL,
            completed_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (market, covered_from, covered_until),
            CHECK (covered_from < covered_until AND covered_until <= completed_at),
            CHECK (covered_from = date_trunc('minute', covered_from, 'UTC')
               AND covered_until = date_trunc('minute', covered_until, 'UTC'))
        )
    """)
    op.execute(f"""
        CREATE TABLE {ACTIVATION} (
            singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
            activated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute(f"""
        CREATE TABLE {CLOSURE} (
            singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
            closed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
                CHECK (closed_at >= TIMESTAMPTZ '2027-01-24 00:00:00+00'),
            status TEXT NOT NULL CHECK (status IN ('INSUFFICIENT_SAMPLE', 'SEALED'))
        )
    """)
    op.execute(f"""
        ALTER TABLE {BARS}
            ADD COLUMN timing_version SMALLINT NOT NULL DEFAULT 1,
            ADD COLUMN label_start_at TIMESTAMPTZ,
            ADD CONSTRAINT ck_upbit_squeeze_timing CHECK (
                (timing_version = 1 AND label_start_at IS NULL)
                OR (timing_version = 2 AND (
                    (NOT sample_eligible AND label_start_at IS NULL)
                    OR (sample_eligible AND label_start_at IS NOT NULL
                        AND state IN ('ON', 'OFF')
                        AND first_received_at < bar_close_at + interval '15 minutes'
                        AND first_received_at >= TIMESTAMPTZ '2026-11-29 00:00:00+00'
                        AND first_received_at < TIMESTAMPTZ '2027-01-24 00:00:00+00'
                        AND label_start_at = date_trunc('minute', first_received_at, 'UTC')
                            + CASE WHEN first_received_at = date_trunc('minute', first_received_at, 'UTC')
                                   THEN interval '0 minutes' ELSE interval '1 minute' END)
                ))
            )
    """)
    op.execute(
        f"CREATE INDEX ix_upbit_minute_coverage_end ON {COVERAGE} (market, covered_until)"
    )
    op.execute("""
        CREATE FUNCTION research.upbit_squeeze_timing_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '%.% is append-only', TG_TABLE_SCHEMA, TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END
        $$
    """)
    for table in (COVERAGE, ACTIVATION, CLOSURE):
        op.execute(f"""
            CREATE TRIGGER reject_update_delete BEFORE UPDATE OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION research.upbit_squeeze_timing_reject_mutation()
        """)
        op.execute(f"""
            CREATE TRIGGER reject_truncate BEFORE TRUNCATE ON {table}
                FOR EACH STATEMENT EXECUTE FUNCTION research.upbit_squeeze_timing_reject_mutation()
        """)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON {COVERAGE}, {ACTIVATION}, {CLOSURE} TO at_app;
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    op.execute(
        f"LOCK TABLE {BARS}, {COVERAGE}, {ACTIVATION}, {CLOSURE} IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {BARS} WHERE timing_version = 2)
               OR EXISTS (SELECT 1 FROM {COVERAGE})
               OR EXISTS (SELECT 1 FROM {ACTIVATION})
               OR EXISTS (SELECT 1 FROM {CLOSURE}) THEN
                RAISE EXCEPTION 'cannot drop Upbit squeeze timing evidence: rows exist'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END
        $$
    """)
    op.execute(f"""
        ALTER TABLE {BARS} DROP CONSTRAINT ck_upbit_squeeze_timing,
            DROP COLUMN label_start_at, DROP COLUMN timing_version
    """)
    for table in (CLOSURE, ACTIVATION, COVERAGE):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP FUNCTION research.upbit_squeeze_timing_reject_mutation()")
