# Binance USD-M quote comparison

`at-binance-usdm-quote-compare.yaml` is an unregistered Dagu copy. It only
records public USD-M WebSocket and public REST quotes; public live prices are
reference observations and never demo fill evidence. The repository does not
install or register this copy.

The collector records at each next UTC 4h bar close while `--duration` is
active. Use `--once` for an on-demand row. Output is append-only JSONL under
`data/records/binance_usdm_quote_compare` unless `--record-dir` is supplied.
The collector requires `BINANCE_USDM_QUOTE_COMPARE_ENABLED=true` exactly.

The Dagu copy creates `/root/at-run/records/binance_usdm_quote_compare` on the
host for UID/GID 10001, then bind-mounts it at the API image's writable
`/app/tmp` path. The collector runs as a module from `/app`, and rows survive
the container's `--rm` cleanup.
