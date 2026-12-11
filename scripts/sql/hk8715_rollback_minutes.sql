-- Run with both collectors and both application images stopped.
-- Run as the migration owner with psql -v ON_ERROR_STOP=1.
BEGIN;

-- Lock bridge inputs before destinations. The research bridge also accesses public.
LOCK TABLE research.kr_candles_1m, research.us_candles_1m IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE public.kr_candles_1m, public.us_candles_1m IN SHARE ROW EXCLUSIVE MODE;

-- Two genuine observations must agree on OHLCV and value before either can win.
DO $rollback$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM public.kr_candles_1m_evidence p
        JOIN research.kr_candles_1m r
          ON (r.time_utc, r.symbol, r.venue) = (p.time, p.symbol, p.venue)
        WHERE p.retrieved_at IS NOT NULL
          AND p.batch_id NOT ILIKE '%backfill%' AND p.batch_id NOT ILIKE 'promote-%'
          AND r.batch_id NOT ILIKE '%backfill%' AND r.batch_id NOT ILIKE 'promote-%'
          AND (p.open, p.high, p.low, p.close, p.volume, p.value)
              IS DISTINCT FROM (r.open, r.high, r.low, r.close, r.volume, r.value)
    ) OR EXISTS (
        SELECT 1
        FROM public.us_candles_1m_evidence p
        JOIN research.us_candles_1m r
          ON (r.time_utc, r.symbol, r.venue) = (p.time, p.symbol, p.exchange)
        WHERE p.retrieved_at IS NOT NULL
          AND p.batch_id NOT ILIKE '%backfill%' AND p.batch_id NOT ILIKE 'promote-%'
          AND r.batch_id NOT ILIKE '%backfill%' AND r.batch_id NOT ILIKE 'promote-%'
          AND (p.open, p.high, p.low, p.close, p.volume, p.value)
              IS DISTINCT FROM (r.open, r.high, r.low, r.close, r.volume, r.value)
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

COMMIT;
