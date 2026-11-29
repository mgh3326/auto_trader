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
| `capital.py` | fixed daily portfolio, paired H2 decomposition and block bootstrap (no I/O) |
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
| `shadow` | first 40 common-complete XNYS sessions starting 2026-12-07 ET | fixed session count |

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

The `shadow` period is a fixed 40-valid-session operational experiment. Before
2026-12-07 ET it refuses before credentials or market data. Run without
`--finalize-shadow` for operational coverage only: complete/missing sessions
and first-receipt availability; this path does not evaluate
signals or P&L. The one final result requires `--finalize-shadow`, exactly 40
common-complete sessions, a sealed manifest and its single registered look.
The final command checks credentials and 40-session readiness first, writes a
hashed immutable bar snapshot beside the output directory, then claims the look
before scoring that frozen input. Missing credentials or fewer than 40 valid
sessions do not consume the look. The first 40 common-complete sessions are
used; missing sessions are listed separately and never filled with zero. The
85-session exploration and any later sealed window are never mixed.

The shadow report also compares the first Alpaca SIP ask after the assumed
entry-bar start and the first SIP bid after 10:00 ET with the bar-assumed prices.
These quote observations do not reprice the bar replay. `first_received_at` and
latency are reported as `unavailable` when the research receipt-time source is
not available to the replay process. Interim checks contain no P&L.

The shadow is neither adoption evidence nor reusable for a later confirmation.
The terminal verdict is `discard`, `redesign`, or `separate confirmation`.
Detection target (+7 bp/day) and decision threshold (+2 bp/day after costs) are
separate. The exploration planner result is informational only: measured H1 SD
30.6933 bp/day at 10 bp implies 296 independent sessions to detect +7 against
+2; the research note's 283 used SD 30. No block-bootstrap power is recomputed
unless a long confirmation is designed later. Alpaca Paper trial sessions and
fills are a separate record and never enter the shadow sample; paper trading
does not depend on this shadow.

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

# Shadow operational quality (no signals or P&L)
uv run python -m research.orb_replay --period shadow \
  --out "$HOME/orb-replay-out/shadow-ops"

# The single registered terminal shadow evaluation, after 40 valid sessions
uv run python -m research.orb_replay --period shadow --finalize-shadow \
  --out "$HOME/orb-replay-out/shadow-final"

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
- `result.json` and `report.md` also include `daily_capital`: per-date H1 returns
  for the fixed 50% QQQ / 50% NVDA allocation and paired `H2 = R(N=2) −
  R(N=1)` at 0/10/25 bp per trade. No-signal capital stays in cash and is not
  reallocated. The primary sample contains only dates when both symbols are
  complete; excluded dates and reasons are listed by symbol. H2 is decomposed
  into both-trade entry-delay P&L, N=1-only avoided P&L and saved cost, and
  no-trade contribution; the components sum to the paired difference.
- H1 and H2 receive circular moving-block bootstrap intervals with 5-session
  blocks as primary and 10/20-session sensitivities. The result records the
  seed (7245), replicate count, daily series, mean and one-sided 97.5% lower
  and upper bounds. A `tuning` run also records the H1 and paired H2 sample
  standard deviations and computes the 80%-power sample size and prospective
  end date for detectable mean +5 bp/day (3 bp above the +2 bp/day threshold),
  using the independent-day approximation. The sealed shadow uses the first 40
  valid sessions and does not estimate block-bootstrap power. See
  `research/experiments/manifests/hk-7245-orb-h1-h2.json` and `HK-7245-ORB` in
  `research/experiments/registry.json` for the frozen design and one final look.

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
