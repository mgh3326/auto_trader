# Binance USD-M P4 live pilot

Keep the pilot on a single operator host with a private, durable mode-0700
directory configured as `BINANCE_USDM_LIVE_PILOT_RECEIPT_DIR`. Preserve this
directory across restarts. The default-off switch is
`BINANCE_USDM_LIVE_PILOT_ENABLED=true` and each invocation requires a typed
`--confirm`. The default runtime limit is two concurrent positions (stage 1 caps). The operator
may supply `BINANCE_USDM_LIVE_PILOT_POSITION_LIMIT` from 1 through 4.

Each order is a LIMIT IOC. The runner uses the fresh REST best ask plus 20 bp
for buys or best bid minus 20 bp for sells, rounding inward to the price tick.
Exits are reduce-only. The 120 USDT entry target is sized with the 2% buffer.
The 126 USDT check only detects overfill from broker evidence. A zero or partial
IOC fill is journaled and the runner sends at most one POST per invocation.

Journal commands use the pilot's configured PostgreSQL service from settings.
Use `python -m scripts.binance_usdm_live_pilot status --confirm` to find the
claim ID. If a refusal receipt is pending, run
`python -m scripts.binance_usdm_live_pilot reconcile --claim <id> --confirm`
using the same receipt directory. If there is no terminal order evidence or
bound refusal receipt, the claim stays unresolved. The runner queries the
order immediately after acknowledgment and persists a matching terminal
observation with status, executed quantity, exchange update time and the
SHA-256 of the canonical JSON response.
If the observation could not be saved before Binance's query retention
expired, keep the claim unresolved and refer it for operator review.
Absence, including `-2013`, carries no terminal evidence and grants no
authority to resend. Kill reports any earlier outstanding entry claims
as well as the entry latch.

The runner also applies Binance's mark-price band before reserving an IOC.
If the price band moves and Binance explicitly rejects the POST with a
recognized price-band code, the runner records a zero-exposure refusal.

Receipt import reports invalid, unbound, or conflicting receipts on stderr.
It preserves those files for operator review and processes unrelated valid
receipts. A receipt issue supplies no evidence for an unresolved order.
