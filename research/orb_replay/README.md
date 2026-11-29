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
| `capital.py` | reusable 50:50 daily-capital metrics, paired H2 decomposition, block bootstrap and sample-size planner (no I/O beyond the XNYS calendar helper) |
| `fetch.py` | Alpaca `GET /v2/stocks/bars`, one session per request, paged by `next_page_token` |
| `sessions.py` | XNYS session dates from `exchange_calendars` |
| `report.py` | result, manifest and markdown; outside-repo check; validation marker |
| `cli.py` | `python -m research.orb_replay` |

No import from `app/`, no database, no scheduler.

`daily_capital_metrics` keeps QQQ and NVDA paired on common-complete dates,
reports H1 N=1 versus cash and same-date H2 N=2 minus N=1 at 0/10/25 bp,
separates symbol-level exclusions, and asserts the H2 decomposition sums exactly.
The deterministic circular block bootstrap preserves date pairing. The
independent-day `plan_sample_size` reports counts only; it does not register or
open a forward period. Tests live in `tests/research/orb_replay/test_capital.py`.

The hk 7245 ORB N=1/N=2 × RVOL family was closed after negative exploration.
No shadow, validation period, forward seal, or test look is registered. See
[`docs/research/7245-orb-negative-result.md`](../../docs/research/7245-orb-negative-result.md)
for the evidence boundary and the final verdict.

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

`validation` requires `--open-validation` and a positive `--test-look N`. Before
credentials or market data are read, the CLI checks
`research/experiments/registry.json` for an entry whose manifest pins the exact
SHA-256 of `rules.py` as `hashes.orb_replay_rule_sha256`, whose canonical
manifest hash matches `manifest_sha256`, and whose `test_looks` includes N for
that manifest. The registry report must exist, match its recorded digest, and
contain the exact manifest and test-look markers. The manifest also pins the
validation session dates, symbol universe and excluded dates with
`orb_replay_sessions_sha256`, `orb_replay_symbols_sha256` and
`orb_replay_excluded_dates_sha256`. A run whose effective sample differs is
refused before credentials or market data are read. The CLI only checks the
registration; it never edits the registry. If the rule or sample is not
registered, create a new sealed manifest, register its canonical hash, append
the complete `test_looks` record and update `k` before opening validation. The
refusal message prints the specific rule hash, look number and registry path to
edit.

Each registered look can be claimed only once. Before fetching, the CLI
atomically creates a claim keyed by hypothesis, manifest hash and look number
in the local user state directory (`~/.local/state/auto_trader/orb_replay/validation-claims`).
Failed or interrupted looks remain consumed, consistent with the experiment
split rules. Use a new hypothesis and sealed test period for another look; a
new output directory does not make an old look reusable.

The marker beside the output directory, `<out>.validation-marker.json`, records
the run count and status (`started`, `completed` or `failed`). Invalid,
unreadable or partial markers refuse validation. Marker updates use a synced
temporary file and atomic rename. Output paths are immutable: existing
directories or files are refused. Use `--force-new-run-id` to choose a fresh,
unique sibling directory while preserving the previous result. Marker count
updates are serialized; a late completion cannot replace a newer attempt's
status.

Use `--exclude-dates FILE` with one ISO date per line (blank lines and `#`
comments are ignored). Matching validation sessions are not fetched or scored;
the report and manifest list those dates as exploration. Other dates in the
file do not affect the selected validation period.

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
  --test-look 1 \
  --out "$HOME/orb-replay-out/validation"

# Exclude previously seen sessions; keep them marked as exploration.
uv run python -m research.orb_replay --period validation --open-validation \
  --test-look 2 --exclude-dates /path/to/seen-dates.txt \
  --out "$HOME/orb-replay-out/validation-2"

# If the requested output already exists, choose a fresh run directory.
uv run python -m research.orb_replay --period tuning --force-new-run-id \
  --out "$HOME/orb-replay-out/tuning"

# Options
#   --symbols NVDA,QQQ          default
#   --request-pause 0.25        seconds between session requests
#   --force-new-run-id          create a unique output directory
#   --exclude-dates FILE        validation dates already seen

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
