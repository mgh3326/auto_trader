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
ADMISSIONS = "research.upbit_squeeze_shadow_admissions"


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
            ADD CONSTRAINT ck_upbit_squeeze_timing CHECK (
                timing_version = 1 OR (timing_version = 2 AND NOT sample_eligible)
            )
    """)
    op.execute(f"""
        CREATE TABLE {ADMISSIONS} (
            market TEXT NOT NULL,
            bar_open_at TIMESTAMPTZ NOT NULL,
            received_at TIMESTAMPTZ NOT NULL,
            label_start_at TIMESTAMPTZ NOT NULL,
            is_release BOOLEAN NOT NULL,
            PRIMARY KEY (market, bar_open_at),
            FOREIGN KEY (market, bar_open_at) REFERENCES {BARS} (market, bar_open_at),
            CHECK (received_at >= bar_open_at + interval '15 minutes'
                AND received_at < bar_open_at + interval '30 minutes'
                AND received_at >= TIMESTAMPTZ '2026-11-29 00:00:00+00'
                AND received_at < TIMESTAMPTZ '2027-01-24 00:00:00+00'),
            CHECK (label_start_at >= received_at
                AND label_start_at < received_at + interval '1 minute'
                AND label_start_at = date_trunc('minute', label_start_at, 'UTC'))
        )
    """)
    op.execute(f"""
        CREATE FUNCTION research.activate_upbit_squeeze() RETURNS boolean
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
            WITH stamp AS MATERIALIZED (SELECT clock_timestamp() AS receipt),
            inserted AS (
                INSERT INTO {ACTIVATION} (activated_at)
                SELECT receipt FROM stamp WHERE receipt <= TIMESTAMPTZ '2026-11-29 00:00:00+00'
                ON CONFLICT (singleton) DO NOTHING RETURNING singleton
            )
            SELECT EXISTS (SELECT 1 FROM inserted) OR EXISTS (SELECT 1 FROM {ACTIVATION})
        $$
    """)
    op.execute(f"""
        CREATE FUNCTION research.close_upbit_squeeze() RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(7266, 0);
            INSERT INTO {CLOSURE} (closed_at, status)
            SELECT receipt, CASE WHEN EXISTS (
                SELECT 1 FROM {ACTIVATION}
                WHERE TIMESTAMPTZ '2027-01-24 00:00:00+00' - GREATEST(
                    activated_at, TIMESTAMPTZ '2026-11-29 00:00:00+00'
                ) >= interval '56 days'
            ) AND (SELECT count(*) FROM {ADMISSIONS} WHERE market = 'KRW-BTC' AND is_release) >= 30
            THEN 'SEALED' ELSE 'INSUFFICIENT_SAMPLE' END
            FROM (SELECT clock_timestamp() AS receipt) AS stamp
            WHERE receipt >= TIMESTAMPTZ '2027-01-24 00:00:00+00'
            ON CONFLICT (singleton) DO NOTHING;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION research.admit_upbit_squeeze(markets text[]) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(7266, 0);
            WITH receipt AS MATERIALIZED (SELECT clock_timestamp() AS received_at)
            INSERT INTO research.upbit_squeeze_shadow_admissions (
                market, bar_open_at, received_at, label_start_at, is_release
            )
            SELECT b.market, b.bar_open_at, received_at,
                   date_trunc('minute', received_at, 'UTC')
                   + CASE WHEN received_at = date_trunc('minute', received_at, 'UTC')
                          THEN interval '0 minutes' ELSE interval '1 minute' END,
                   b.state = 'OFF' AND EXISTS (
                       SELECT 1 FROM research.upbit_squeeze_shadow_admissions AS previous
                       JOIN research.upbit_squeeze_shadow_bars AS winner USING (market, bar_open_at)
                       WHERE previous.market = b.market AND previous.bar_open_at = b.bar_open_at - interval '15 minutes'
                         AND winner.state = 'ON'
                   )
            FROM receipt
            CROSS JOIN research.upbit_squeeze_shadow_activation AS activation
            JOIN research.upbit_squeeze_shadow_bars AS b ON b.market = ANY($1)
            WHERE b.timing_version = 2 AND b.state IN ('ON', 'OFF')
              AND b.bar_close_at <= received_at AND received_at < b.bar_close_at + interval '15 minutes'
              AND received_at >= GREATEST(TIMESTAMPTZ '2026-11-29 00:00:00+00', activation.activated_at)
              AND received_at < TIMESTAMPTZ '2027-01-24 00:00:00+00'
            ON CONFLICT (market, bar_open_at) DO NOTHING
            ;
        END
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION research.activate_upbit_squeeze(), research.close_upbit_squeeze(), research.admit_upbit_squeeze(text[]) FROM PUBLIC"
    )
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
    for table in (COVERAGE, ACTIVATION, CLOSURE, ADMISSIONS):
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
                GRANT SELECT, INSERT ON {COVERAGE} TO at_app;
                GRANT SELECT ON {ACTIVATION}, {CLOSURE}, {ADMISSIONS} TO at_app;
                GRANT EXECUTE ON FUNCTION research.activate_upbit_squeeze(), research.close_upbit_squeeze(), research.admit_upbit_squeeze(text[]) TO at_app;
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    op.execute(
        f"LOCK TABLE {BARS}, {COVERAGE}, {ACTIVATION}, {CLOSURE}, {ADMISSIONS} IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {BARS} WHERE timing_version = 2)
               OR EXISTS (SELECT 1 FROM {COVERAGE})
               OR EXISTS (SELECT 1 FROM {ACTIVATION})
               OR EXISTS (SELECT 1 FROM {CLOSURE})
               OR EXISTS (SELECT 1 FROM {ADMISSIONS}) THEN
                RAISE EXCEPTION 'cannot drop Upbit squeeze timing evidence: rows exist'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END
        $$
    """)
    op.execute(f"""
        ALTER TABLE {BARS} DROP CONSTRAINT ck_upbit_squeeze_timing,
            DROP COLUMN timing_version
    """)
    op.execute(
        "DROP FUNCTION research.activate_upbit_squeeze(), research.close_upbit_squeeze(), research.admit_upbit_squeeze(text[])"
    )
    for table in (ADMISSIONS, CLOSURE, ACTIVATION, COVERAGE):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP FUNCTION research.upbit_squeeze_timing_reject_mutation()")
