-- Run with both collectors and both application images stopped.
-- Run as the migration owner with psql -v ON_ERROR_STOP=1.
BEGIN;

-- The owner reconciles both hypertables atomically. A join-based UPDATE may
-- decompress more rows than the transaction limit even when few receipts change.
SET LOCAL timescaledb.max_tuples_decompressed_per_dml_transaction = 0;

-- Lock bridge inputs before destinations. The research bridge also accesses public.
LOCK TABLE research.kr_candles_1m, research.us_candles_1m IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE public.kr_candles_1m, public.us_candles_1m IN SHARE ROW EXCLUSIVE MODE;

-- Genuine observations must agree on OHLCV and on value when both know it.
DO $rollback$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_proc
        WHERE oid IN (
            'public.guard_kr_candles_1m_update()'::regprocedure,
            'public.guard_us_candles_1m_update()'::regprocedure
        )
          AND pg_catalog.pg_get_userbyid(proowner) <> current_user
    ) THEN
        RAISE EXCEPTION 'Application rollback requires the minute guard owner';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM public.kr_candles_1m_evidence p
        JOIN research.kr_candles_1m r
          ON (r.time_utc, r.symbol, r.venue) = (p.time, p.symbol, p.venue)
        WHERE p.retrieved_at IS NOT NULL
          AND p.batch_id NOT ILIKE '%backfill%' AND p.batch_id NOT ILIKE 'promote-%'
          AND r.batch_id NOT ILIKE '%backfill%' AND r.batch_id NOT ILIKE 'promote-%'
          AND (
              (p.open, p.high, p.low, p.close, p.volume)
                  IS DISTINCT FROM (r.open, r.high, r.low, r.close, r.volume)
              OR (p.value IS NOT NULL AND r.value IS NOT NULL AND p.value <> r.value)
          )
    ) OR EXISTS (
        SELECT 1
        FROM public.us_candles_1m_evidence p
        JOIN research.us_candles_1m r
          ON (r.time_utc, r.symbol, r.venue) = (p.time, p.symbol, p.exchange)
        WHERE p.retrieved_at IS NOT NULL
          AND p.batch_id NOT ILIKE '%backfill%' AND p.batch_id NOT ILIKE 'promote-%'
          AND r.batch_id NOT ILIKE '%backfill%' AND r.batch_id NOT ILIKE 'promote-%'
          AND (
              (p.open, p.high, p.low, p.close, p.volume)
                  IS DISTINCT FROM (r.open, r.high, r.low, r.close, r.volume)
              OR (p.value IS NOT NULL AND r.value IS NOT NULL AND p.value <> r.value)
          )
    ) THEN
        RAISE EXCEPTION 'Research and public receipts disagree; application rollback blocked';
    END IF;
END
$rollback$;

-- Copy the whole winning receipt. Research wins a genuine timestamp tie.
INSERT INTO research.kr_candles_1m AS r
    (time_utc, symbol, venue, open, high, low, close, volume, value,
     session_date_kst, session_segment, source, retrieved_at, batch_id)
SELECT time, symbol, venue, open, high, low, close, volume, value,
       session_date_kst, session_segment, source, retrieved_at, batch_id
FROM public.kr_candles_1m_evidence
WHERE retrieved_at IS NOT NULL
  AND batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%'
ON CONFLICT (time_utc, symbol, venue) DO UPDATE SET
    open = EXCLUDED.open,
    high = EXCLUDED.high,
    low = EXCLUDED.low,
    close = EXCLUDED.close,
    volume = EXCLUDED.volume,
    value = EXCLUDED.value,
    session_date_kst = EXCLUDED.session_date_kst,
    session_segment = EXCLUDED.session_segment,
    source = EXCLUDED.source,
    retrieved_at = EXCLUDED.retrieved_at,
    batch_id = EXCLUDED.batch_id
WHERE r.batch_id ILIKE '%backfill%' OR r.batch_id ILIKE 'promote-%'
   OR EXCLUDED.retrieved_at < r.retrieved_at;

INSERT INTO research.us_candles_1m AS r
    (time_utc, symbol, venue, open, high, low, close, volume, value,
     session_date, session_segment, source, retrieved_at, batch_id)
SELECT time, symbol, exchange, open, high, low, close, volume, value,
       session_date, session_segment, source, retrieved_at, batch_id
FROM public.us_candles_1m_evidence
WHERE retrieved_at IS NOT NULL
  AND batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%'
ON CONFLICT (time_utc, symbol, venue) DO UPDATE SET
    open = EXCLUDED.open,
    high = EXCLUDED.high,
    low = EXCLUDED.low,
    close = EXCLUDED.close,
    volume = EXCLUDED.volume,
    value = EXCLUDED.value,
    session_date = EXCLUDED.session_date,
    session_segment = EXCLUDED.session_segment,
    source = EXCLUDED.source,
    retrieved_at = EXCLUDED.retrieved_at,
    batch_id = EXCLUDED.batch_id
WHERE r.batch_id ILIKE '%backfill%' OR r.batch_id ILIKE 'promote-%'
   OR EXCLUDED.retrieved_at < r.retrieved_at;

-- Apply the same winning research evidence to public before either image
-- resumes. The guard permits only its owner to reconcile genuine receipts.
UPDATE public.kr_candles_1m AS b
SET session_date_kst = r.session_date_kst,
    session_segment = r.session_segment,
    source = r.source,
    retrieved_at = r.retrieved_at,
    batch_id = r.batch_id,
    receipt_ohlcv = jsonb_build_array(r.open, r.high, r.low, r.close, r.volume, r.value)
FROM public.kr_candles_1m_evidence p
JOIN research.kr_candles_1m r
  ON (r.time_utc, r.symbol, r.venue) = (p.time, p.symbol, p.venue)
WHERE (b.time, b.symbol, b.venue) = (p.time, p.symbol, p.venue)
  AND p.batch_id NOT ILIKE '%backfill%' AND p.batch_id NOT ILIKE 'promote-%'
  AND r.batch_id NOT ILIKE '%backfill%' AND r.batch_id NOT ILIKE 'promote-%'
  AND r.retrieved_at <= p.retrieved_at
  AND (p.retrieved_at, p.batch_id, p.session_date_kst, p.session_segment, p.source, p.value)
      IS DISTINCT FROM
      (r.retrieved_at, r.batch_id, r.session_date_kst, r.session_segment, r.source, r.value);

UPDATE public.us_candles_1m AS b
SET session_date = r.session_date,
    session_segment = r.session_segment,
    source = r.source,
    retrieved_at = r.retrieved_at,
    batch_id = r.batch_id,
    receipt_ohlcv = jsonb_build_array(r.open, r.high, r.low, r.close, r.volume, r.value)
FROM public.us_candles_1m_evidence p
JOIN research.us_candles_1m r
  ON (r.time_utc, r.symbol, r.venue) = (p.time, p.symbol, p.exchange)
WHERE (b.time, b.symbol, b.exchange) = (p.time, p.symbol, p.exchange)
  AND p.batch_id NOT ILIKE '%backfill%' AND p.batch_id NOT ILIKE 'promote-%'
  AND r.batch_id NOT ILIKE '%backfill%' AND r.batch_id NOT ILIKE 'promote-%'
  AND r.retrieved_at <= p.retrieved_at
  AND (p.retrieved_at, p.batch_id, p.session_date, p.session_segment, p.source, p.value)
      IS DISTINCT FROM
      (r.retrieved_at, r.batch_id, r.session_date, r.session_segment, r.source, r.value);

COMMIT;
