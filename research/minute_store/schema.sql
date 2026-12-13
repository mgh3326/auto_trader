-- Research minute-bar store (hk 8885). Target: the desktop research Postgres
-- (TimescaleDB), NOT the pi production DB; AT alembic does not manage it.
-- Idempotent: safe to apply repeatedly (`python -m research.minute_store init`).

CREATE EXTENSION IF NOT EXISTS timescaledb;

-- KR 1-minute bars. time_utc is the bar START. Sources: KIS (venue KRX|NXT,
-- venue-pure) and TOSS (venue COMBINED, one KRX+NXT feed; venue_pure=false from
-- the NXT launch 2025-03-04).
CREATE TABLE IF NOT EXISTS kr_minute_bars (
    venue           text             NOT NULL CHECK (venue IN ('KRX', 'NXT', 'COMBINED')),
    symbol          text             NOT NULL,
    time_utc        timestamptz      NOT NULL,
    session_date    date             NOT NULL,          -- KST trading date
    open            double precision NOT NULL,
    high            double precision NOT NULL,
    low             double precision NOT NULL,
    close           double precision NOT NULL,
    volume          double precision NOT NULL,
    value           double precision,                   -- NULL when not provable
    value_reason    text,                              -- why value is NULL
    value_basis     text,                              -- KIS_ACML_DIFF | CLOSE_X_VOLUME_SYNTHETIC
    session_segment text             NOT NULL,
    source          text             NOT NULL,         -- KIS | TOSS
    adjustment      text,                              -- price adjustment basis, as returned
    is_padding      boolean,                           -- TOSS volume-zero placeholder
    venue_pure      boolean          NOT NULL DEFAULT true,
    batch_id        text             NOT NULL CHECK (batch_id LIKE '%backfill%'),
    fetched_at      timestamptz      NOT NULL,
    UNIQUE (venue, symbol, time_utc, source)
);
SELECT create_hypertable('kr_minute_bars', 'time_utc',
    chunk_time_interval => INTERVAL '30 days', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS kr_minute_bars_symbol_time
    ON kr_minute_bars (symbol, time_utc DESC);

-- US 1-minute bars. time_utc is the bar START (UTC); session_date is the
-- America/New_York trading date. Alpaca SIP is consolidated: venue 'SIP'.
CREATE TABLE IF NOT EXISTS us_minute_bars (
    venue           text             NOT NULL,
    symbol          text             NOT NULL,
    time_utc        timestamptz      NOT NULL,
    session_date    date             NOT NULL,
    open            double precision NOT NULL,
    high            double precision NOT NULL,
    low             double precision NOT NULL,
    close           double precision NOT NULL,
    volume          double precision NOT NULL,
    trade_count     bigint,
    vwap            double precision,
    session_segment text             NOT NULL,
    source          text             NOT NULL,         -- ALPACA
    batch_id        text             NOT NULL CHECK (batch_id LIKE '%backfill%'),
    fetched_at      timestamptz      NOT NULL,
    UNIQUE (symbol, time_utc, source)
);
SELECT create_hypertable('us_minute_bars', 'time_utc',
    chunk_time_interval => INTERVAL '30 days', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS us_minute_bars_symbol_time
    ON us_minute_bars (symbol, time_utc DESC);

-- One row per symbol x venue x day KIS fetch attempt; append-only history
-- (an error row is followed by a later ok row when the day is retried).
-- Resume treats status ok|empty as complete.
CREATE TABLE IF NOT EXISTS backfill_manifest (
    id                bigserial   PRIMARY KEY,
    source            text        NOT NULL,
    tr_id             text        NOT NULL,
    symbol            text        NOT NULL,
    venue             text        NOT NULL,
    day               date        NOT NULL,
    status            text        NOT NULL CHECK (status IN ('ok', 'empty', 'error')),
    reason            text,
    rows              integer     NOT NULL,            -- bars in the fetched day
    rows_inserted     integer     NOT NULL,            -- new rows (ON CONFLICT DO NOTHING)
    calls             integer     NOT NULL,
    pages             integer     NOT NULL,
    rows_raw          integer     NOT NULL,
    rows_other_date   integer     NOT NULL,
    oldest_date_any   date,
    end_reason        text        NOT NULL,
    first_bar         timestamptz,
    last_bar          timestamptz,
    segments          jsonb       NOT NULL DEFAULT '{}',
    null_value        integer     NOT NULL DEFAULT 0,
    skipped_invalid   integer     NOT NULL DEFAULT 0,
    sha256            text,                            -- of the day's parquet bytes
    bytes             bigint,
    params            jsonb       NOT NULL,
    adjustment_basis  text        NOT NULL,
    batch_id          text        NOT NULL,
    fetched_at        timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS backfill_manifest_key
    ON backfill_manifest (symbol, venue, day);

-- One row per loaded corpus file (resumable loaders, row-count evidence).
CREATE TABLE IF NOT EXISTS load_manifest (
    id              bigserial   PRIMARY KEY,
    corpus          text        NOT NULL,
    file_key        text        NOT NULL,              -- path relative to the corpus root
    target_table    text        NOT NULL,
    status          text        NOT NULL CHECK (status IN ('done', 'error')),
    rows_expected   bigint      NOT NULL,              -- parquet footer
    rows_read       bigint      NOT NULL,
    rows_inserted   bigint      NOT NULL,
    reason          text,
    batch_id        text        NOT NULL,
    loaded_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS load_manifest_key ON load_manifest (corpus, file_key);
