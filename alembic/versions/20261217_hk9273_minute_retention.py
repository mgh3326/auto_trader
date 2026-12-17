"""Remove 365-day retention from public 1m candles; compression stays.

Decision dr-8714-1 (hk 8714, 2026-12-17): minute chunks are compressed after
seven days and never dropped. Compression policies are untouched. The public
KR/US continuous aggregates keep their 365-day retention.
"""

from alembic import op

revision = "20261217_hk9273_noretention"
down_revision = "20261215_hk9124_liquidity_codes"
branch_labels = None
depends_on = None

MINUTES = (
    "public.kr_candles_1m",
    "public.us_candles_1m",
    "public.crypto_candles_1m",
)


def _apply(statements: list[str]) -> None:
    # Same plain-PostgreSQL guard as hk 8937: the migration shape test runs on
    # plain PostgreSQL; the operational role requires TimescaleDB.
    body = ";\n".join(statements)
    op.execute(f"""
        DO $minute_retention$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_extension WHERE extname = 'timescaledb') THEN
                IF current_user = 'at_migration_owner' THEN
                    RAISE EXCEPTION 'timescaledb is required for operational minute storage';
                END IF;
                RETURN;
            END IF;
            {body};
        END
        $minute_retention$;
    """)


def upgrade() -> None:
    _apply(
        [
            f"PERFORM remove_retention_policy('{table}', if_exists => TRUE)"
            for table in MINUTES
        ]
    )


def downgrade() -> None:
    _apply(
        [
            f"PERFORM remove_retention_policy('{table}', if_exists => TRUE)"
            for table in MINUTES
        ]
        + [
            f"PERFORM add_retention_policy('{table}', INTERVAL '365 days')"
            for table in MINUTES
        ]
    )
