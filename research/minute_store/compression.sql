-- Compression for chunks older than 30 days (hk 8885). Applied by `init`
-- unless --no-compression-policy: bulk-load history FIRST, then enable it, so
-- backfill inserts do not land in already-compressed chunks.
-- [unverified on TimescaleDB 2.32.3] settings use the long-standing
-- compress_* options; a columnstore rename in newer releases keeps them as aliases.

ALTER TABLE kr_minute_bars SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'venue, symbol',
    timescaledb.compress_orderby = 'time_utc'
);
SELECT add_compression_policy('kr_minute_bars', INTERVAL '30 days', if_not_exists => TRUE);

ALTER TABLE us_minute_bars SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'symbol',
    timescaledb.compress_orderby = 'time_utc'
);
SELECT add_compression_policy('us_minute_bars', INTERVAL '30 days', if_not_exists => TRUE);
