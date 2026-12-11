-- Run with both collectors and both application images stopped.
-- Run as the migration owner with psql -v ON_ERROR_STOP=1.
BEGIN;

-- Lock bridge inputs before destinations. The research bridge also accesses public.
LOCK TABLE research.kr_candles_1m, research.us_candles_1m IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE public.kr_candles_1m, public.us_candles_1m IN SHARE ROW EXCLUSIVE MODE;

-- The old reader must see the same evidence. Preserve immutable research rows
-- and abort the rollback prerequisite if a key has divergent evidence.
DO $rollback$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM public.kr_candles_1m_evidence p
        JOIN research.kr_candles_1m r
          ON (r.time_utc, r.symbol, r.venue) = (p.time, p.symbol, p.venue)
        WHERE p.retrieved_at IS NOT NULL
          AND p.batch_id NOT ILIKE '%backfill%' AND p.batch_id NOT ILIKE 'promote-%'
          AND (p.open, p.high, p.low, p.close, p.volume, p.value, p.session_date_kst,
               p.session_segment, p.source, p.retrieved_at, p.batch_id)
              IS DISTINCT FROM
              (r.open, r.high, r.low, r.close, r.volume, r.value, r.session_date_kst,
               r.session_segment, r.source, r.retrieved_at, r.batch_id)
    ) OR EXISTS (
        SELECT 1
        FROM public.us_candles_1m_evidence p
        JOIN research.us_candles_1m r
          ON (r.time_utc, r.symbol, r.venue) = (p.time, p.symbol, p.exchange)
        WHERE p.retrieved_at IS NOT NULL
          AND p.batch_id NOT ILIKE '%backfill%' AND p.batch_id NOT ILIKE 'promote-%'
          AND (p.open, p.high, p.low, p.close, p.volume, p.value, p.session_date,
               p.session_segment, p.source, p.retrieved_at, p.batch_id)
              IS DISTINCT FROM
              (r.open, r.high, r.low, r.close, r.volume, r.value, r.session_date,
               r.session_segment, r.source, r.retrieved_at, r.batch_id)
    ) THEN
        RAISE EXCEPTION 'Research and public receipts disagree; application rollback blocked';
    END IF;
END
$rollback$;

INSERT INTO research.kr_candles_1m
    (time_utc, symbol, venue, open, high, low, close, volume, value,
     session_date_kst, session_segment, source, retrieved_at, batch_id)
SELECT time, symbol, venue, open, high, low, close, volume, value,
       session_date_kst, session_segment, source, retrieved_at, batch_id
FROM public.kr_candles_1m_evidence
WHERE retrieved_at IS NOT NULL
  AND batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%'
ON CONFLICT (time_utc, symbol, venue) DO NOTHING;

INSERT INTO research.us_candles_1m
    (time_utc, symbol, venue, open, high, low, close, volume, value,
     session_date, session_segment, source, retrieved_at, batch_id)
SELECT time, symbol, exchange, open, high, low, close, volume, value,
       session_date, session_segment, source, retrieved_at, batch_id
FROM public.us_candles_1m_evidence
WHERE retrieved_at IS NOT NULL
  AND batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%'
ON CONFLICT (time_utc, symbol, venue) DO NOTHING;

COMMIT;
