# ORB 1-bar vs 2-bar replay (hk 7197)

Research-only replay of one fixed opening-range rule on Alpaca SIP 1-minute bars
for `NVDA` and `QQQ`. It reproduces the rule the operator tests by hand on
TradingView, on data AT is entitled to use. It is not a performance sample and
it does not tune anything.

## The rule (fixed)

- **H** = the highest high of the 09:30–09:34 ET bars (five bars, by bar start).
- **Signal**: a bar starting 09:35–09:58 ET whose close is strictly above H for
  N consecutive bars, N ∈ {1, 2}. A close at or below H resets the run.
- **Entry** at the next bar's open (at the latest 09:59). **Exit** at the open of
  the 10:00 ET bar. At most one trade per symbol per day; no entry at or after 10:00.
- A day lacking any of the 31 bars 09:30–10:00 is **incomplete** and unscored.
  A complete day with no signal is a **no-trade** day.
- **Costs**: 0, 10 and 25 bp round trip, subtracted per trade.

## Layout

| file | role |
|---|---|
| `rules.py` | pure engine: bars in, per-day and per-symbol results out (no I/O) |
| `fetch.py` | Alpaca `GET /v2/stocks/bars`, one session per request, paged by `next_page_token` |
| `sessions.py` | XNYS session dates from `exchange_calendars` |
| `report.py` | result, manifest and markdown; outside-repo check; validation marker |
| `cli.py` | `python -m research.orb_replay` |

No import from `app/`, no database, no scheduler.

## Data source

- Host: `data.alpaca.markets` only. `follow_redirects=False`; no other host is
  contacted.
- Request: `timeframe=1Min`, `feed=sip`, `adjustment=raw`, `sort=asc`, one
  session at a time (09:30–10:01 ET), paged until `next_page_token` is empty.
- Keys: environment variables `ALPACA_DATA_API_KEY_ID` and
  `ALPACA_DATA_API_SECRET_KEY` (the names AT's Alpaca data code already reads).
  Keys are never printed. A missing key is reported by variable name only.

## Periods

| `--period` | dates | sessions |
|---|---|---|
| `tuning` | 2026-06-01 .. 2026-09-30 | 85 |
| `validation` | 2026-10-01 .. 2026-11-27 | 41 |

`validation` refuses to run unless `--open-validation` is passed. It writes a
marker next to the output directory, `<out>.validation-marker.json`, recording a
run count and status (`started`, `completed` or `failed`). A second validation
run for the same output prints a warning and shows `run_count: 2`.

## Commands

Run these from the repository root. Put the output **outside** the repo; a path
inside the repo is refused before any request is sent. Keys stay in your shell
environment and are never written to a file.

```bash
export ALPACA_DATA_API_KEY_ID=...        # set in your shell; do not commit
export ALPACA_DATA_API_SECRET_KEY=...

# Tuning period (no marker)
uv run python -m research.orb_replay --period tuning --out "$HOME/orb-replay-out/tuning"

# Validation period (requires the explicit flag; writes the marker)
uv run python -m research.orb_replay --period validation --open-validation \
  --out "$HOME/orb-replay-out/validation"

# Options
#   --symbols NVDA,QQQ          default
#   --request-pause 0.25        seconds between session requests

# Offline tests (no network, no database)
uv run pytest tests/research/orb_replay -q
```

Exit codes: `0` written; `2` refused before any request (usage, validation
flag, repo-inside output, missing keys); `1` fetch or payload error (the
validation marker is marked `failed`).

## Output

Written to the output directory, deterministic for the same bars:

- `result.json` — per symbol and N: sessions, scored, trade, no-trade and
  incomplete days; every trade (session date, signal bar, entry and exit time and
  price, gross bp); incomplete days with reasons; per cost: total bp, mean bp,
  win rate, max drawdown of cumulative bp.
- `report.md` — the same data as markdown tables.
- `manifest.json` — per symbol: fetched bar count and a SHA-256 per session day
  over the canonical bars (start time in ET, OHLCV as exact decimal text).

Decimal fields are fixed-precision strings. Timestamps appear only in the
validation marker.

## What this is not

- Not a performance sample. The output is a reading of one rule over one window.
  Treat it as evidence that the rule is read the same way as the hand replay.
- Not a strategy, scoring or order change. Nothing here writes to AT's database
  or sends an order, and no scheduler runs it.
- The eight sessions replayed by hand (consult `at-tradingview-research-chart-boundary`)
  are not in the repository, so no fixture reproduces them here. The design
  session runs the live replay and compares those entry times.
