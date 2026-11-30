# Upbit virtual fill and first-capture retro (hk 7591)

Read-only research tools. Nothing here places, previews, cancels or changes an
order. The package imports no application code and every SQL statement is a SELECT.

## What it answers

1. **`fill`** — for a decision (market, side, decision time, limit, quantity, and for
   a buy the KRW available), what would fill against the book **displayed at the
   decision time**. A buy crosses the best ask, a sell crosses the best bid, both at
   the displayed price and size, with the Upbit fee (0.05% per side). A bar touching
   a price is not a fill; later books, bars and news never enter a decision.
   Outcomes are separate values: `filled`, `partially_filled`,
   `no_fill_not_crossed`, `no_fill_no_book`, `fill_size_unknown`, `zero_funds`,
   `no_confirmed_holdings`.
2. **`retro`** — for surging symbols on one KST day: when each first appeared in the
   stored data (one-minute bars, candidate snapshots, exchange notices), the stored
   book/spread/depth at the first candidate capture, and the closed reasons that kept
   it from being executable.

## Book sources

| Source | Holds | Proves fill size |
|---|---|---|
| `recorder_frame` (fillwire recorder files under `upbit/YYYY-MM-DD/<MARKET>.jsonl[.gz]`) | displayed best bid/ask and size at each frame | yes |
| `stored_snapshot` (`public.upbit_exec_candidate_rows`, hk 7356) | top prices and band depth; no top-level size; only candidate markets | no (`fill_size_unknown`) |

A book is usable at a decision only when received no later than the decision and no
earlier than 5 seconds before it. Nothing deeper than the displayed top is walked; a
remainder beyond the top size is reported unfilled.

## Commands

Both subcommands run in one `READ ONLY` transaction with an 8 s statement timeout.
The database URL comes from the environment variable named by `--database-url-env`
(default `DATABASE_URL`) and is never printed. Reports must be written outside the
repository checkout (`--out`).

```bash
# Surge retro for 2026-11-30 KST (default symbols EUL, GEOD, CASHCAT, ELSA)
uv run python -m research.upbit_virtual_fill retro --date 2026-11-30 \
  --out /path/outside/repo/retro-2026-11-30.md

# Fills from a decision file, recorder frames first, stored snapshots as fallback
uv run python -m research.upbit_virtual_fill fill --decisions /path/outside/repo/decisions.json \
  --recorder-root /path/to/fillwire/recordings --out /path/outside/repo/fills.json
```

`decisions.json` is `{"decisions": [...]}`. Decimals are JSON strings. Timestamps need
an offset. A sell needs `holdings` (quantity, `confirmed_at`, source) confirmed at or
before `decided_at`; a sell without it is `no_confirmed_holdings`, never a candidate.
Decisions may hold account holdings, so keep the file outside the repository.

```json
{"decisions": [
  {"id": "btc-buy-1", "market": "KRW-BTC", "side": "buy",
   "decided_at": "2026-11-30T01:00:00+00:00", "limit_price": "150000000",
   "quantity": "0.001", "available_krw": "200000"},
  {"id": "eth-sell-1", "market": "KRW-ETH", "side": "sell",
   "decided_at": "2026-11-30T01:00:00+00:00", "limit_price": "4000000",
   "quantity": "0.1",
   "holdings": {"quantity": "0.1", "confirmed_at": "2026-11-30T00:00:00+00:00",
                "source": "toss_snapshot"}}
]}
```

## Limits (stated, not modeled)

- Snapshots keep no top-level size, so a stored-snapshot book never proves a fill quantity.
- Recorder coverage is whatever the fillwire recorder captured; a missing day is reported
  per market (`recorder_missing_days`), not filled in.
- Minimum order size, tick size, resting orders that later cross, and unsupported
  sessions or refused permissions are not checked: no order path exists here.
- Candidate snapshots only cover top-N candidate markets, so a symbol with no candidate
  row was not captured by any snapshot. That says nothing about its book.
- Binance demo fills are not Upbit fill evidence and are not used.

## Tests

`uv run pytest tests/research/upbit_virtual_fill -q`. Pure model, book and retro logic,
the decision loader, the CLI without a database, and the static guard (no application
imports, SELECT-only SQL). Database round trips are CI; this package adds no migration.
