# hk 7262 — US ORB + relative-volume exploration on the 2016–2024 Alpaca SIP corpus

Status: **exploration only**. No strategy was registered, no orders were placed,
no DB/broker/network access was used, and the sealed 2025+ holdout was never
opened (enforced by a guard that refuses `year>=2025` partitions; verified
`holdout_opened=false` in the corpus manifest). This document reports in-sample
results; it is not adoption evidence.

**Bias labels (apply to every number below):**

- `SURVIVORSHIP_BIASED=TRUE` — the corpus universe is the top-500 US names by
  dollar volume **frozen at a 2024 snapshot**. Names delisted before 2024 are
  absent, so results are biased *upward*; the negative findings below are, if
  anything, conservative in that dimension.
- **Stocks only — no ETFs.** QQQ and SPY are absent from the corpus (verified:
  zero ETF-like symbols among the 499 present). See §2.
- Alpaca SIP feed, 1-minute bars, split-adjusted prices. NVDA's 2024-06-10
  10:1 split produces no volume discontinuity in first-5-minute volume
  (median daily window volume stays ~40–80M through the split), consistent
  with adjusted share counts.

Code: `research/orb_rvol/` (extract → outcomes → selection → metrics → run),
tests in `tests/research/orb_rvol/` (33 tests, all passing). Artifacts
(parquet + JSON + auto-report) live outside git at
`~/work/at-research/orb/`.

## 1. Verdict

**No variant passes the paper-trial gate.** At 10 bp round-trip cost, the gate
requires all of: 5-session moving-block-bootstrap 95% lower bound of the daily
mean > 0, positive mean in ≥ 6 of 9 years, and no single year contributing > 40%
of total bp. Every one of the 18 primary/secondary cells fails; the closest
fails all three prongs.

Closest cell — **NVDA, N=1, RVOL ≥ 1.5** (NVDA-only because QQQ is absent):

| cost | days | trades | hit | mean bp/day | boot5 95% CI | pos years | worst yr | max-yr share | gate |
|---|---|---|---|---|---|---|---|---|---|
| 0 bp | 2259 | 139 | 0.604 | +1.11 | [-0.04, +2.33] | 7/9 | 2023 (-1.8) | 0.34 | — |
| **10 bp** | 2259 | 139 | 0.554 | **+0.49** | **[-0.66, +1.69]** | **5/9** | **2023 (-2.4)** | **0.57** | **FAIL** |
| 25 bp | 2259 | 139 | 0.453 | -0.43 | [-1.60, +0.76] | 4/9 | 2023 (-3.1) | — | FAIL |

It fails on the CI lower bound (-0.66 < 0), on year count (5 < 6), and on
concentration (2021 alone is 57% of total bp). The RVOL filter clearly helps
monotonically — it removes the worst trades — but not enough to clear the bar
at realistic costs. At 0 bp several cells look acceptable, which says the edge,
if any, is smaller than 10 bp round-trip.

## 2. ⚠️ QQQ is not in the corpus — the 50:50 basket is NVDA-only

The brief's Rule-A basket is QQQ + NVDA at 50:50. The corpus contains **499
symbols and zero ETFs**; QQQ (and SPY) do not exist in it. Every "basket"
number below is therefore **100% NVDA**, not 50:50. Consequences:

- Results measure a single mega-cap momentum name, not a diversified
  index+single-name mix. NVDA's 2016–2024 run (AI capex supercycle) is one of
  the strongest single-name trends in the sample; a QQQ leg would have damped
  both the gains and the 2022 drawdown.
- Any paper round trip gated on this exploration must either (a) source QQQ
  1-minute SIP bars separately and re-run, or (b) be explicitly re-specced as
  NVDA-only by the operator. This is flagged, not silently absorbed.

## 3. Exact rule text — closest variant (does NOT qualify)

Recorded for completeness so the paper-trial discussion has a concrete spec.
This is in-sample exploration output, **not** a recommendation:

> **ORB-N1-RVOL15 (NVDA only).** Each US session, for NVDA:
> 1. Require all 31 one-minute bars 09:30–10:00 ET present with positive,
>    non-inverted prices, else the day is unscored.
> 2. Opening range H = highest high of the 09:30–09:34 bars.
> 3. RVOL gate: first-5-minute (09:30–09:34) volume ÷ mean of the prior 14
>    sessions' first-5-minute volumes, prior sessions only. Trade only if
>    RVOL ≥ 1.5; undefined RVOL (insufficient history or incomplete first-5)
>    means no trade.
> 4. Signal: first bar close strictly above H scanning 09:35–09:58 ET
>    (N=1: a single close; N=2 variant requires two consecutive closes).
> 5. Entry: next bar open (latest 09:59). Exit: 10:00 ET bar open.
>    One trade per symbol per day. Round-trip cost 10 bp.
> 6. Portfolio: single name, so daily bp/day = that name's net bp on trade
>    days, 0 on no-trade days; incomplete days excluded from the denominator.

Result: +0.49 bp/day, CI [-0.66, +1.69], 5/9 positive years, worst year 2023
(-2.4), max year share 0.57 → **fails the gate** (§5).

## 4. Data and method

### Corpus → window extraction

- Source: `~/work/herdr-artifacts/us-intraday-corpus-v1`,
  `dataset/freq=1m/market=us/year=YYYY/part-*.parquet`, one symbol per file,
  409.6M rows total, zero nulls in OHLCV fields. Window used: 2016-01-01 –
  2024-12-31 (train/validation split per manifest; 2025+ sealed).
- Extracted 09:30–10:00 ET window per (symbol, session): **30,432,185 rows**,
  **499 symbols**, **2,264 sessions**, stored at
  `~/work/at-research/orb/data/window/year=*/`. A guard in
  `research/orb_rvol/extract.py` refuses `year >= 2025` partitions, and every
  file is additionally resolved (symlinks followed) and required to stay
  inside the allowed root with no `holdout`/`year>=2025` component and
  `st_nlink == 1`, so an aliased part file cannot smuggle sealed data in.
- **Expected-session roster** (`data/roster/year=YYYY.parquet`): every
  (symbol, session) where the symbol has ≥1 bar anywhere in the day —
  1,048,569 pairs. Symbol-days absent from the window extraction entirely
  (stock traded but zero 09:30–10:00 bars) are scored `incomplete`/
  `missing_bars` rather than dropped silently.
- Timestamps stored UTC; `session_date` derived in America/New_York per the
  manifest's timestamp policy.
- All output parquets carry the corpus schema metadata forward
  (`SURVIVORSHIP_BIASED=TRUE`, `corpus_id`, …) plus `hk_task=7262`, so a
  standalone reader sees the bias label; `report.md` and `results.json`
  (strict JSON, `allow_nan=False`) state it too.

### Outcomes

`research/orb_rvol/outcomes.py` evaluates every (symbol, session, N∈{1,2})
with semantics identical to the registered reference engine
`research/orb_replay/rules.py` (`orb-1bar-vs-2bar/v1`):

- H = max high over 09:30–09:34; signal = bar close strictly above H for N
  consecutive bars scanning 09:35–09:58 (a close ≤ H resets the run); entry =
  next bar open (≤ 09:59); exit = 10:00 bar open; gross bp =
  (exit − entry)/entry × 10⁴; at most one trade per symbol-day.
- A day missing any of the 31 window bars, with a duplicated minute, or with
  a non-positive/inverted price is `incomplete` and unscored.

2,097,138 outcome rows (2,095,226 window-derived + 1,912 roster-added
incomplete rows for fully-absent symbol-days). Correctness: a randomized
test compares the vectorized engine against the Decimal `evaluate_day`
reference (all match), **and** a spot check rebuilt `Bar` objects from real
NVDA corpus rows and matched `evaluate_day` on 10/10 sampled sessions
exactly (status, signal minute, gross bp).

### RVOL selection

- first5_vol(d) = sum of volume over the 09:30–09:34 bars (requires all 5 bars).
- RVOL(d) = first5_vol(d) / mean(first5_vol over the prior 14 sessions),
  prior sessions only — computed causally, no same-day or future data.
  Defined only when first5 is complete on d **and** all prior 14 sessions have
  defined first5; otherwise undefined.
- 452,254 defined (symbol, session) cells; NVDA has 2,219/2,264 defined
  (undefined = first ~14 sessions of 2016 plus rare incomplete first-5 days).
- Filter-on treats undefined RVOL as **no trade** (conservative: no
  look-ahead, no imputation). Under the ≥1.0 gate, 413 of NVDA's 1,139 N=1
  trade-days qualify; under ≥1.5, 139.
- Per-symbol gated variants are emitted as their own cells
  (`base:sym:NVDA:n1:rvol>=1.0` etc.) — identical numbers to the basket rows
  here only because the basket has one member.

### Daily-capital metric (hk 7245 definitions, reimplemented)

hk 7245's `research/orb_replay/capital.py` is **not merged** (branch
`wk/hk7245-orb-prereg`, commit `0fb4f39b1`), so its definitions were
reimplemented locally in `research/orb_rvol/metrics.py` and this is noted per
the brief:

- bp/day on **allocated capital**: fixed equal weight per basket name;
  a no-trade name contributes 0 bp (cash); costs are round-trip bp subtracted
  per trade.
- Basket cells use **common-complete sessions**: a session is scored only if
  every basket symbol is non-incomplete that day; incomplete days are excluded
  from the denominator and counted separately, not zeroed. (With NVDA-only,
  2,259 of 2,264 sessions score; 5 incomplete.)
- Broad-universe cells: relaxed = drop incomplete names, renormalize; strict =
  drop the whole session if any selected name is incomplete.
- "Expected session" comes from the extract roster (any bar that day), so a
  symbol-day with zero window bars counts as incomplete — the reference
  engine's empty-session semantics. Only 956 such pairs existed corpus-wide.
- Significance: 5-session circular moving-block bootstrap, 5,000 reps, seed
  7262, 95% percentile CI on the daily mean.
- Gate (from the operator's priority update): at 10 bp, CI lower bound > 0
  AND positive-year count ≥ 6/9 AND max single-year share of total bp ≤ 0.40.

## 5. Primary results — fixed QQQ+NVDA basket (degenerates to NVDA-only)

N ∈ {1,2} × RVOL {off, ≥1.0, ≥1.5} × costs {0, 10, 25} bp. Daily-capital bp/day,
50:50 intended / 100% NVDA actual. `base:sym:*` rows are the per-symbol view —
emitted per threshold (`base:sym:NVDA:n1:rvol>=1.0`), numerically identical to
the basket rows here only because the basket has one member.

### Headline @ 10 bp (the paper-trial cost assumption)

| cell | days | trades | hit | mean bp/day | boot5 95% CI | pos yrs | worst yr | max-yr share | gate |
|---|---|---|---|---|---|---|---|---|---|
| n1, RVOL off | 2259 | 1139 | 0.471 | -3.08 | [-5.52, -0.65] | 3/9 | 2022 (-9.3) | — | FAIL |
| n1, RVOL ≥1.0 | 2259 | 413 | 0.479 | -1.41 | [-3.18, +0.38] | 5/9 | 2022 (-9.1) | — | FAIL |
| **n1, RVOL ≥1.5** | 2259 | 139 | 0.554 | **+0.49** | [-0.66, +1.69] | 5/9 | 2023 (-2.4) | 0.57 | **FAIL** |
| n2, RVOL off | 2259 | 1019 | 0.456 | -3.20 | [-5.42, -1.00] | 1/9 | 2024 (-7.5) | — | FAIL |
| n2, RVOL ≥1.0 | 2259 | 360 | 0.508 | -0.83 | [-2.38, +0.68] | 4/9 | 2024 (-5.1) | — | FAIL |
| n2, RVOL ≥1.5 | 2259 | 128 | 0.555 | +0.17 | [-0.86, +1.20] | 5/9 | 2024 (-1.3) | 0.96 | FAIL |

### Full cost grid @ {0, 10, 25} bp — mean bp/day [boot5 95% CI], pos years, trades

| cell | 0 bp | 10 bp | 25 bp |
|---|---|---|---|
| n1 off | +1.96 [-0.49,+4.37] 6/9, 1139 tr | -3.08 [-5.52,-0.65] 3/9 | -10.64 [-13.13,-8.18] 0/9 |
| n1 rvol≥1.0 | +0.41 [-1.35,+2.19] 6/9, 413 tr | -1.41 [-3.18,+0.38] 5/9 | -4.16 [-5.97,-2.34] 2/9 |
| n1 rvol≥1.5 | +1.11 [-0.04,+2.33] 7/9, 139 tr | +0.49 [-0.66,+1.69] 5/9 | -0.43 [-1.60,+0.76] 4/9 |
| n2 off | +1.32 [-0.91,+3.49] 6/9, 1019 tr | -3.20 [-5.42,-1.00] 1/9 | -9.96 [-12.21,-7.72] 0/9 |
| n2 rvol≥1.0 | +0.76 [-0.78,+2.26] 6/9, 360 tr | -0.83 [-2.38,+0.68] 4/9 | -3.22 [-4.82,-1.66] 0/9 |
| n2 rvol≥1.5 | +0.74 [-0.29,+1.79] 6/9, 128 tr | +0.17 [-0.86,+1.20] 5/9 | -0.68 [-1.73,+0.34] 4/9 |

Reading: the strategy is roughly break-even gross (+0.7 to +2.0 bp/day at 0
bp) and every bp of cost lands almost linearly on the daily mean (≈ 0.5–0.6
bp/day per 10 bp round-trip, consistent with ~half of days trading). The
RVOL filter's value is real but modest: it roughly halves the traded days and
removes the left tail (n1 worst-year mean improves from -9.3 to -2.4 at ≥1.5),
yet cannot manufacture an edge that costs then erase.

### Per-year mean bp/day @ 10 bp (scored days per year ≈ 250)

| cell | 2016 | 2017 | 2018 | 2019 | 2020 | 2021 | 2022 | 2023 | 2024 | pos |
|---|---|---|---|---|---|---|---|---|---|---|
| n1 off | -2.75 | -6.46 | -2.93 | +1.98 | +3.18 | +1.94 | -9.28 | -5.40 | -8.02 | 3/9 |
| n1 rvol≥1.0 | -0.10 | +0.24 | +0.53 | +0.82 | +3.48 | +3.89 | -9.10 | -7.09 | -5.41 | 5/9 |
| n1 rvol≥1.5 | +1.20 | -0.03 | +1.49 | +0.35 | +2.29 | +2.54 | -0.43 | -2.36 | -0.63 | 5/9 |
| n2 off | -2.00 | -6.34 | -2.02 | -1.22 | -1.06 | +0.11 | -5.59 | -3.08 | -7.54 | 1/9 |
| n2 rvol≥1.0 | +0.06 | -0.83 | +1.36 | -0.33 | +2.05 | +2.71 | -4.01 | -3.40 | -5.11 | 4/9 |
| n2 rvol≥1.5 | +0.09 | -0.70 | +0.99 | -0.08 | +1.05 | +1.47 | +0.75 | -0.69 | -1.34 | 5/9 |

The ≥1.5 cells are positive in the momentum years (2020–21) and roughly flat
elsewhere; 2022's crash is muted but 2023–24 still bleed slowly. No cell is
consistently positive — the "edge" is regime-dependent.

### Per-symbol table

Degenerate by construction: the intended basket has one present member.

| symbol | cell | trades | hit@10bp | mean bp/day | pos yrs |
|---|---|---|---|---|---|
| NVDA | n1, RVOL off | 1139 | 0.471 | -3.08 | 3/9 |
| NVDA | n1, RVOL ≥1.0 | 413 | 0.479 | -1.41 | 5/9 |
| NVDA | n1, RVOL ≥1.5 | 139 | 0.554 | +0.49 | 5/9 |
| NVDA | n2, RVOL off | 1019 | 0.456 | -3.20 | 1/9 |
| NVDA | n2, RVOL ≥1.0 | 360 | 0.508 | -0.83 | 4/9 |
| NVDA | n2, RVOL ≥1.5 | 128 | 0.555 | +0.17 | 5/9 |

QQQ: **absent — no rows exist.** Status counts for NVDA (n=1): trade 1,139,
no_trade 1,120, incomplete 5 of 2,264 sessions. Corpus-wide incomplete share
(n=1): 34.4% of expected symbol-sessions (dominated by thin small-caps;
irrelevant to the NVDA-only basket but material for §6).

## 6. Secondary — universe change (top-20 by first-5-min RVOL vs all names)

Reported after the primary per the operator's ordering. N=1, same
breakout/entry/exit, equal weight across selected names, costs {0,10,25} bp.
Two incomplete-handling variants for the top-20 cell: `relaxed` (drop
incomplete names, renormalize) and `strict` (drop session if any selected
name incomplete). @ 10 bp:

| cell | scored days | trades | hit | mean bp/day | boot5 95% CI | pos yrs | worst yr |
|---|---|---|---|---|---|---|---|
| all names, relaxed | 2261 | 330,783 | 0.413 | -4.40 | [-5.04, -3.77] | **0/9** | 2022 |
| top-20 RVOL, relaxed | 2233 | 19,992 | 0.435 | -3.80 | [-4.84, -2.74] | **0/9** | 2022 |
| top-20 RVOL, strict | 1731 | 15,662 | 0.438 | -3.62 | [-4.82, -2.41] | **0/9** | 2022 |

- Every broad cell is **statistically significantly negative** at 10 bp —
  this is not noise, it is a reliable loser. At 0 bp the all-names cell is
  +0.40 bp/day (CI [-0.25,+1.04], 8/9 pos years): gross edge ≈ 0, costs decide.
- RVOL top-20 selection helps modestly (-3.80 vs -4.40 relaxed) by trading
  fewer, higher-volume names, but nowhere near enough.
- **Paired check (common scored sessions):** the standalone gap above mixes a
  universe change with a change in sampled dates (2,261 vs 2,233 days).
  Measuring top-20 minus all-names on the *same* sessions gives a smaller,
  still-insignificant delta at 10 bp: **+0.44 bp/day, CI [-0.35, +1.24]**
  (relaxed, n=2,233) and **+0.47, CI [-0.46, +1.38]** (strict, n=1,731).
  At 25 bp the relaxed delta is +0.84, CI [+0.05, +1.64] — selection helps
  more when costs are high, but both legs remain deeply negative.
  Under the 09:45 early exit the paired delta turns *negative* (-0.17 bp/day
  @10bp relaxed): early exit hurts the high-RVOL names more.
- Per-symbol dispersion @10bp (n=1, relaxed): **92.4% of the 499 symbols are
  negative**; median -4.39 bp/day; the best cells are tiny-sample artifacts
  (FCNCA 3 days, HUBB 6 days). The negative result is broad-based, not driven
  by a few names.
- Strict mode drops ~500 sessions (22% of days) because at least one of 20
  selected small-caps is incomplete — a real operational cost of the
  top-20-RVOL design on this corpus.
- This **contradicts the published Zarattini/Barbon/Aziz result** (+41.6%/yr
  on their ORB+RVOL variant). The differences are material: they trade
  long *and short*, use ATR-based stops and different exits, trade futures/
  ETFs not survivor-biased cash equities, and hold different session rules.
  Our variant — long-only, 30-minute fixed hold, 10:00 exit, next-bar-open
  fills — is a much weaker cousin. The corpus cannot adjudicate their rule;
  it only says *this* rule loses.

## 7. Exit/no-trade variant — 09:45 ET early stop (the one permitted variant)

Same cells, exit at the 09:45 bar open instead of 10:00 (entries ≥ 09:45
become no-trade). @ 10 bp:

| cell | trades | hit | mean bp/day | boot5 95% CI | pos yrs |
|---|---|---|---|---|---|
| n1 off | 864 | 0.418 | -3.76 | [-5.30, -2.15] | 1/9 |
| n1 rvol≥1.0 | 329 | 0.404 | -1.97 | [-3.19, -0.76] | 3/9 |
| n1 rvol≥1.5 | 119 | 0.471 | -0.37 | [-1.20, +0.49] | 5/9 |
| n2 off | 706 | 0.407 | -3.38 | [-4.65, -2.10] | 0/9 |
| n2 rvol≥1.0 | 260 | 0.415 | -1.23 | [-2.11, -0.32] | 2/9 |
| n2 rvol≥1.5 | 98 | 0.418 | -0.38 | [-1.04, +0.27] | 1/9 |
| broad all, relaxed | 245,210 | 0.374 | -3.46 | [-3.81, -3.13] | 0/9 |
| broad top20, relaxed | 15,038 | 0.405 | -3.48 | [-4.09, -2.88] | 0/9 |
| broad top20, strict | 11,827 | 0.407 | -3.63 | [-4.32, -2.97] | 0/9 |

The early stop does **not** rescue the primary comparison — every NVDA cell
is equal or worse than its 10:00-exit counterpart (best cell -0.37 vs +0.49
for the same n1/rvol≥1.5 spec), and cutting the last 15 minutes removes more
winners than losers there. The broad-universe cells are the exception: the
all-names relaxed mean *improves* from -4.40 to -3.46 bp/day (top-20 cells
move only ~±0.3), so the early exit helps the diversified book slightly —
but every broad cell remains strongly negative, and the paired top-20-minus-
all delta turns negative under this exit. No cell becomes viable.

## 8. What a registered test would need

Nothing here qualifies for registration under the gate. If the operator still
wants a paper round trip, the honest path is:

1. **Resolve the QQQ gap.** Either pull QQQ 1-minute SIP bars from Alpaca
   (not in this corpus) and re-run the 50:50 basket, or re-spec the trial as
   NVDA-only and accept single-name concentration. Do not paper-trade a
   "QQQ+NVDA" rule that was never tested.
2. **Acknowledge the gate failure explicitly.** The closest cell fails CI,
   year-count, and concentration prongs. A paper trial would be exploring
   *below* the evidence bar, justified only as cheap forward data collection —
   which is a legitimate reason, but should be stated as such.
3. **Survivorship bias disclosure.** Any registered/prereg'd version inherits
   `SURVIVORSHIP_BIASED=TRUE`. For a real verdict, re-run on a point-in-time
   universe (include delistings) before drawing conclusions.
4. **Registered-test plumbing** (when a variant is chosen): a new prereg doc
   under `research/experiments/`, strategy code behind the repo's strategy
   registration path, Alpaca **paper** account only, next-bar-open fills with
   the same 10 bp cost assumption, and a forward window — the 2025+ holdout
   stays sealed until its own unsealing decision.
5. **Do not tune on this result.** The ≥1.5 threshold was a sensitivity row,
   not a selected optimum; picking it *because* it scored best here would be
   the definition of overfitting the exploration.

## 9. Reproduction

```bash
# extraction: window bars + expected-session roster
# (guards refuse year>=2025 and aliased/sealed files)
cd /Users/mgh3326/work/auto_trader.hk7262-orb-rvol-explore && \
  .venv/bin/python -m research.orb_rvol.extract \
    --corpus ~/work/herdr-artifacts/us-intraday-corpus-v1 \
    --out ~/work/at-research/orb/data/window
# roster-only regeneration (cheap two-column scan, no window rewrite):
#   ... extract --corpus ... --out ... --roster-only
# full pipeline (~2.5 min)
.venv/bin/python -m research.orb_rvol.run \
  --window-dir ~/work/at-research/orb/data/window \
  --out-dir ~/work/at-research/orb/results
# outputs: ~/work/at-research/orb/results/{outcomes,selections,rvol}.parquet,
#          results.json (strict JSON), report.md
# roster:   ~/work/at-research/orb/data/roster/year=YYYY.parquet
```

Tests: `uv run pytest tests/research/orb_rvol -v` (33 tests: extract guard
incl. symlink/hardlink/sealed-file refusal, N=1/N=2 equivalence vs
`orb_replay.rules.evaluate_day` incl. randomized property test, roster
expected-session merge, RVOL causality, metric/gate/drawdown/paired-delta
math).

## 10. Caveats

- **Survivorship bias** (see header): universe frozen at 2024 top-500;
  delisted names absent → all results biased upward. The broad-universe
  negative result would likely be *worse* on a true point-in-time universe.
- **No ETFs**: QQQ/SPY absent; NVDA-only basket is a different, more
  concentrated bet than specified.
- **Fill assumption**: next-bar open, full size, no partial fills or
  liquidity constraint; 10/25 bp are flat round-trip guesses, not measured
  Alpaca paper spreads.
- **Incomplete handling**: expected sessions come from the roster (any bar
  that day); basket cells exclude incomplete sessions (common-complete);
  broad strict drops ~22% of sessions. NVDA itself has only 5 incomplete
  days, so the primary table is barely affected; the roster added just 956
  fully-absent symbol-days corpus-wide (incomplete share 0.343→0.344).
- **RVOL edge cases**: undefined RVOL (first ~14 sessions of 2016, incomplete
  first-5) → no trade under filter-on. 23 early-2016 NVDA N=1 trade-days had
  undefined RVOL and mean gross -42 bp — the gate's conservative treatment
  removes exactly these.
- **Bootstrap**: 5-session blocks assume weak dependence beyond 5 days;
  yearly means (n≈250 days each) are noisy — 9 "years" is a small sample for
  the sign-stability prong.
- **Split adjustment**: prices split-adjusted; volume shows no discontinuity
  at NVDA's 2024-06-10 10:1 split, consistent with adjusted share counts.
- **Holdout**: 2025+ partitions never read; all numbers are 2016–2024 in-sample.
