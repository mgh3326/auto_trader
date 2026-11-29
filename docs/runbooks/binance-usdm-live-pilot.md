# Binance USD-M P4 live pilot

Keep the pilot on a single operator host with a private, durable mode-0700
directory configured as `BINANCE_USDM_LIVE_PILOT_RECEIPT_DIR`. Preserve this
directory across restarts. The default-off switch is
`BINANCE_USDM_LIVE_PILOT_ENABLED=true` and each invocation requires a typed
`--confirm`. The first run defaults to one concurrent position. The operator
may supply `BINANCE_USDM_LIVE_PILOT_POSITION_LIMIT` from 1 through 4.

Each order is a LIMIT IOC. The runner uses the fresh REST best ask plus 20 bp
for buys or best bid minus 20 bp for sells, rounding inward to the price tick.
Exits are reduce-only. The 60 USDT entry target is sized with the 2% buffer.
The 63 USDT check only detects overfill from broker evidence. A zero or partial
IOC fill is journaled and the runner sends at most one POST per invocation.

Use `python -m scripts.binance_usdm_live_pilot status --confirm` to find the
claim ID. If a refusal receipt is pending, run
`python -m scripts.binance_usdm_live_pilot reconcile --claim <id> --confirm`
using the same receipt directory. If there is no terminal order evidence or
bound refusal receipt, the claim stays unresolved. Kill reports any earlier
outstanding entry claims as well as the entry latch.

The runner also applies Binance's mark-price band before reserving an IOC.
If the price band moves and Binance explicitly rejects the POST with a
recognized price-band code, the runner records a zero-exposure refusal.
