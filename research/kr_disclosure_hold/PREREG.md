# KR disclosure-HOLD first round — pre-registration (hk 7299)

Status: draft, k = 0. Registered before any test window is read. Hypothesis id
`H-7299-kr-disclosure-hold`; manifest `research/experiments/manifests/h-7299-kr-disclosure-hold.json`.

## Question

For a KR buy candidate that the price rule has already selected, does holding
the entry (skipping it) when an official dilution disclosure was received
before the decision time improve net return versus entering it anyway, and
versus a price-only filter that removes the same number of entries? Two
populations are judged separately: the breakout leg and the pullback control.

This round does not place orders, change the buy gate, or write to any
production table.

## Data and points in time

- Market: KRX only (fills only on `research.kr_candles_1m` with `venue = 'KRX'`).
  Toss combined bars are never used for venue-specific checks.
- Candidate bars: KST 09:00 to 09:15 minute bars (`session_segment = 'KRX_REGULAR'`).
  Decision time `t` = 09:15:00 KST, using the close of the bar that starts 09:14.
- Entry: the bar starting 09:15 KST, fill price = its **high** (conservative).
  No bar with volume greater than zero means the candidate is `no_entry_bar`
  (not zero, not filled).
- Exit: the bar starting 15:19 KST on the next trading session of the market
  calendar (XKRX), fill price = its **low** (conservative). Missing bar means
  `no_exit_bar`.
- Round-trip cost: 0.40 % of notional (the cost table used by ROB-1054/1055).
  Net return = exit / entry − 1 − 0.004.
- Dilution disclosure: a `market_events` row with `source = 'dart'`,
  `category = 'disclosure'`, `market = 'kr'`, whose report name (after removing
  whitespace and `[...]` tags) starts with one of
  `유상증자결정` (rights issue), `전환사채권발행결정` (convertible bond),
  `신주인수권부사채권발행결정` (bond with warrant). `주요사항보고서(` is stripped first.
- Receipt time, in order of preference:
  1. `published_at` with `published_precision` `minute` or `second`;
  2. the `HH:MM` in `raw_payload_json.rcept_dt`, read as KST on `event_date`;
  3. otherwise date precision only.
  The disclosure is **available** at `max(receipt_at, first_received_at)` when
  `first_received_at` is known (point in time: a row we had not yet ingested at
  decision time cannot have been acted on). With date precision only and
  `first_received_at` known, availability is `first_received_at`.

## Hold states (per candidate, per decision)

Window: the disclosure's `event_date` falls in the HOLD_SESSIONS = 5 trading
sessions before the decision day, or on the decision day. Precedence:

1. `held` — an available dilution disclosure before `t` (B skips the entry).
2. `unknown_time` — date precision only, received on the decision day, time unknown.
3. `not_yet_collected` — at least one DART ingestion partition for a session in
   the window (`market_event_ingestion_partitions`, `source = 'dart'`,
   `category = 'disclosure'`, `market = 'kr'`) is not `succeeded`.
   Absence is then not evidence of no disclosure.
4. `late_ingest` — a disclosure received before `t` that we first held after `t`.
5. `no_disclosure` — none of the above.

Only `held` skips an entry. `unknown_time` and `not_yet_collected` stay entered
in B and are counted; their share among filled A trades must be at most 20 %
or the verdict is INSUFFICIENT.

## Candidate generator (fixed; no parameter is tuned)

For each session D, with all KRX regular bars 09:00–09:14:

- Incomplete opening window (any of the 15 bars missing, or value NULL) → excluded and counted.
- `tv15` = sum of bar `value` over the 15 bars (traded value, KRW).
- `ret15` = close(09:14) / open(09:00) − 1.
- `rel` = ret15 − median(ret15 over complete symbols that session).
- Top-N = the 20 complete symbols with the largest `tv15` (ties: symbol ascending).
- **Breakout leg**: top-N, `close(09:14) > max(high of 09:00–09:04)` and `rel > 0`.
- **Pullback control leg** (proxy for the undervalued/pullback leg of ROB-6039):
  top-N with `rel <= 0`.

## Arms (identical candidates, times, exits, costs)

- **A — price only**: every filled candidate of the leg.
- **B — price + hold**: A minus candidates with state `held`.
- **C — matched price filter**: per session, remove the same number of filled
  candidates as B removed that session, lowest `tv15` first (ties: symbol
  ascending). Entry count and exposure per session match B by construction.

## Returns and portfolio view

- Trade return = net return above.
- Daily return of an arm = mean of the net returns of trades **entered** that
  session; 0 on a session with no entry (non-entry days count).
- Equity = product of (1 + daily return) over every trading session of the window.
- Max drawdown = largest peak-to-trough decline of equity.

## Metrics reported per arm and leg

n trades, fill rate (filled / candidates), median net, mean net, share of
positive net, mean of the top 25 % minus the bottom 25 % (by net), max drawdown,
mean entry slippage (entry high / decision close − 1), sample counts per
hold state and per dilution kind, and for the skipped set (A minus B):
losses avoided = −sum of negative net, gains missed = sum of positive net.

## Verdict (pre-registered; no other rule)

Per leg, comparing B with A and C:

- **INSUFFICIENT** if A has fewer than 30 filled trades, the skipped set has
  fewer than 10 trades, or the unknown-state share of A exceeds 20 %.
- **PASS** if: median net(B) > median net(A), median net(B) > median net(C),
  mean net(B) > mean net(C), and the sum of net over the skipped set is negative
  (holding avoided a net loss on balance).
- **FAIL** otherwise.

The report states the leg verdict; it does not generalise to other markets,
other dilution types, or the live buy gate.

## Windows and sealing

- Design window `2026-01-02..2026-09-30`: read only for mechanics, collection
  coverage and sample planning. Not judged. The ROB-1054/1055 windows were
  already spent by those hypotheses, so this window carries no verdict.
- Test window `2026-10-01..2026-11-27` (sealed): the first look on this
  hypothesis. Not read before this registration. The run refuses this window
  unless the registry holds a look entry for this manifest hash (see the run guard).
- `k` = 0. Every test look appends a `test_looks` entry and increments `k`.

## Frozen code and data pins

- Code: `research/kr_disclosure_hold/` (spec, events, market, arms, data, run).
  The first test look pins the code SHA in the manifest (`code_sha` is pending).
- Inputs: every run records the sha256 of the canonical rows it read, the git
  commit SHA, and the host name. Outputs go outside the repository.

## Stopping and scope

- Stop at the first test look. Changing any rule above is a new manifest
  version (new hash, `previous_manifest_sha256`), not a re-run.
- Out of scope: other dilution types, NXT/after-hours venues, US, crypto,
  orders, the buy gate, scheduler registration, production table writes.
