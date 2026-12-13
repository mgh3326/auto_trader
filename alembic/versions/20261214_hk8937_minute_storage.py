"""Compress operational minute chunks after seven days and retain 365 days.

Downgrade decompresses all affected chunks before disabling compression. This
can take time and disk space. Restoring 90-day retention makes older equity
chunks eligible for removal on the next policy run.
"""

# expand-contract: contract-step 8937

from alembic import op

revision = "20261214_hk8937_minute_storage"
down_revision = "20261214_hk8924_binance_fills"
branch_labels = None
depends_on = None

# Group each series together at the non-time part of its conflict key.
MINUTES = {
    "public.kr_candles_1m": "symbol, venue",
    "public.us_candles_1m": "symbol, exchange",
    "public.crypto_candles_1m": "instrument_id",
}
EQUITY_RETENTION = tuple(
    f"public.{market}_candles_{width}"
    for market in ("kr", "us")
    for width in ("1m", "5m", "15m", "30m", "1h")
)


def upgrade() -> None:
    for table in EQUITY_RETENTION:
        op.execute(f"SELECT remove_retention_policy('{table}', if_exists => TRUE)")
    for table in (*EQUITY_RETENTION, "public.crypto_candles_1m"):
        op.execute(f"SELECT add_retention_policy('{table}', INTERVAL '365 days')")
    for table, segment in MINUTES.items():
        op.execute(
            f"ALTER TABLE {table} SET (timescaledb.compress, "
            f"timescaledb.compress_segmentby = '{segment}', "
            "timescaledb.compress_orderby = 'time DESC')"
        )
        op.execute(f"SELECT add_compression_policy('{table}', INTERVAL '7 days')")


def downgrade() -> None:
    for table in MINUTES:
        op.execute(f"SELECT remove_compression_policy('{table}')")
        op.execute(
            "SELECT decompress_chunk("
            "format('%I.%I', chunk_schema, chunk_name)::regclass, if_compressed => TRUE) "
            "FROM timescaledb_information.chunks "
            f"WHERE hypertable_schema = 'public' AND hypertable_name = '{table.split('.')[1]}' "
            "AND is_compressed"
        )
        op.execute(f"ALTER TABLE {table} SET (timescaledb.compress = FALSE)")
    for table in (*EQUITY_RETENTION, "public.crypto_candles_1m"):
        op.execute(f"SELECT remove_retention_policy('{table}')")
    for table in EQUITY_RETENTION:
        op.execute(f"SELECT add_retention_policy('{table}', INTERVAL '90 days')")
