#!/usr/bin/env bash
# Read-only AT exports for hk 8592: bash export_at.sh OUT_DIR  (needs `ssh pi`).
#
# Writes one snapshot generation OUT_DIR/at/<UTC stamp>/ (pointer OUT_DIR/at/current) with the three pipe-separated files run.py reads,
# each with the header row the loaders skip (db_1m, db_1d) or key on (notices):
#   db_1m.psv    venue_symbol|em|open|high|low|close|base_volume|trade_count|ing
#   db_1d.psv    venue_symbol|day|open|high|low|close|base_volume|quote_volume|is_closed|ing
#   notices.psv  source|source_event_id|symbol|symbols|provider_created|published|first_rx|bf|kind|title
# `em` is epoch minutes; every timestamp is UTC written without an offset (the loaders
# read an offset-less string as UTC); `first_rx` keeps microseconds. `trade_count` is empty (the collector stores none).
set -euo pipefail
out=${1:?usage: export_at.sh OUT_DIR}
mkdir -p "$out"

mkdir -p "$out/at"
stage=$(mktemp -d "$out/at/.stage.XXXXXX")
trap 'rm -rf "$stage"' EXIT

run_sql() { # stdin: one SELECT; runs in a READ ONLY transaction and rolls back
  { echo "BEGIN READ ONLY; SET LOCAL statement_timeout='60s';"; cat; echo "; ROLLBACK;"; } |
    ssh pi "docker exec -i -u postgres at-pg psql -v ON_ERROR_STOP=1 -p 25432 -d auto_trader -X -A -F '|' -P footer=off -q" |
    grep -v -E '^(BEGIN|SET|ROLLBACK)$'
}

MARKETS="'KRW-BTC','KRW-ETH','KRW-SOL','KRW-XRP','KRW-LINK'"
UPBIT="i.venue='upbit' and i.product='spot' and i.venue_symbol in ($MARKETS)"

run_sql > "$stage/db_1m.psv" <<SQL
select i.venue_symbol, (extract(epoch from time)/60)::bigint as em, open, high, low, close, base_volume,
  coalesce(trade_count::text,'') as trade_count,
  to_char(ingested_at at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS') as ing
from public.crypto_candles_1m c join public.crypto_instruments i on i.id=c.instrument_id
where $UPBIT and time >= '2026-11-16' and time < '2026-12-09 05:00+00' order by 1,2
SQL

run_sql > "$stage/db_1d.psv" <<SQL
select i.venue_symbol, to_char(time at time zone 'UTC','YYYY-MM-DD') as day, open, high, low, close, base_volume,
  quote_volume, is_closed, to_char(ingested_at at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS') as ing
from public.crypto_candles_1d c join public.crypto_instruments i on i.id=c.instrument_id
where $UPBIT and time >= '2026-11-16' and time < '2026-12-09' order by 1,2
SQL

run_sql > "$stage/notices.psv" <<'SQL'
select source, source_event_id, coalesce(symbol,'') as symbol, coalesce(array_to_string(symbols,','),'') as symbols,
  to_char(provider_created_at at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS') as provider_created,
  to_char(published_at at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS') as published,
  to_char(first_received_at at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US') as first_rx,
  coalesce(backfilled::text,'') as bf, coalesce(raw_payload_json->>'notice_kind','') as kind,
  replace(replace(left(coalesce(title,''),90),'|','/'),E'\n',' ') as title
from public.market_events
where source in ('upbit_notice','bithumb_notice') and event_date >= '2026-11-16' and event_date < '2026-12-10'
order by source, provider_created_at
SQL

# publish only after every query succeeded: one immutable generation directory, then one
# atomic switch of the `current` pointer (readers resolve it once and read that generation)
for f in db_1m db_1d notices; do
  [ -s "$stage/$f.psv" ] || { echo "empty export: $f" >&2; exit 1; }
done
gen="$out/at/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$out/at"
mv "$stage" "$gen"
trap - EXIT
# the link target is the generation's basename: a relative symlink target is resolved from
# the link's own directory, so it is correct for absolute and relative OUT_DIR alike
python3 -c 'import os,sys; t=sys.argv[1]+".tmp"; os.path.lexists(t) and os.remove(t); os.symlink(sys.argv[2], t); os.replace(t, sys.argv[1])' "$out/at/current" "$(basename "$gen")"
echo "$(cd "$gen" && pwd -P)"
