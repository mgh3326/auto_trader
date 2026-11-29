# Upbit notice hold study (hk 7316)

The pure engine in `engine.py` classifies risk evidence at each existing
candidate's decision time and compares the existing price-only signal, a
notice-hold arm, a previously registered matched price-control arm, and cash.
It does not produce signals or write to runtime or ledger tables.

Registration and limitations are in [`PREREG.md`](PREREG.md). Registry entry
`HK-7316-upbit-notice-hold` starts at `k=0`; no test window is opened. The
research CLI offers a catalog-only preflight now and accepts a prepared AT-only
JSON snapshot for scoring only after a counted look, sealed manifest, and
matching manifest/report hashes are present. It validates registration before
opening the snapshot file.

The scoring snapshot contains `look`, `window` (the exact registered test
period), `collector_start_at`, `coverage_windows` (complete intervals with a
known baseline), `notices` (provider and first-receipt times, plus revision
observation time when present), and `candidates` (existing candidate metadata,
net return, horizon, and previously registered matched-control membership).
All timestamps must be timezone-aware; returns are decimal strings. The CLI
prints metrics to stdout and does not write files or database rows.

## Read-only pi API container command

After this change is in the deployed API image, run:

```bash
ssh pi 'ACTIVE_API=shiftgate-at-api-$(cat /root/at-run/api-active-color); docker exec "$ACTIVE_API" /app/.venv/bin/python -m research.upbit_notice_hold.cli --preflight'
```

The command runs a `READ ONLY` transaction, checks only whether the required AT
tables exist, and prints `test_window_opened: false`. It does not read rows,
notice payloads, candidate prices, outcomes, or any sealed test window. Exit
codes are `0` for all catalog entries present, `2` when a required source table
is absent, and `1` for a sanitized database error.
