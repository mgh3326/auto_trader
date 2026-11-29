# US ETF tactical allocation replication (hk 7339)

Research only. No orders, no broker or database access, no scheduler. The
engine replicates four monthly US ETF allocation rules and two benchmarks so
that our own results can be judged against a pre-registered criterion. The
third-party Quantus figures are references, never a verdict.

Pre-registration: `research/experiments/manifests/hk-7339-us-etf-taa.json`
(registry id `hk-7339-us-etf-taa`). Result report:
`research/experiments/reports/hk-7339-us-etf-taa.md`.

## Rules replicated

Rule text is the Quantus reference page recorded in hk doc
`results/2026-11-29/at-m1-quantus-details` (read-only capture, 2026-11-29).
Momentum uses month-end closes: the return over k months is the signal-day
close over the close of the month k months earlier.

| Rule | Canary | Attack set | Selection | Defense |
|---|---|---|---|---|
| HAA balanced | TIP mean(1,3,6,12m) > 0 | SPY, IWM, VEA, VWO, VNQ, DBC, IEF, TLT | top 4 of 8 by mean(1,3,6,12m), 25% each; a selected asset with mean <= 0 moves its 25% to defense | 100% to max(BIL, IEF) when TIP <= 0 |
| HAA simple | TIP and SPY mean > 0 | SPY | 100% SPY | 100% to max(BIL, IEF) otherwise |
| BAA-G12 | SPY, VWO, VEA, BND: 13612W score 12*r1+4*r3+2*r6+r12 all > 0 | SPY, QQQ, IWM, VGK, EWJ, VWO, VNQ, DBC, GLD, TLT, HYG, LQD; top 6 by price / mean of 13 month-ends, 1/6 each | attack mode | defense: TIP, DBC, GLD, IEF, TLT, LQD, HYG; top 3 by the same ratio, 1/3 each; a defense asset with ratio <= 1 is swapped to BIL |
| DAA | VWO, BND: 13612W score | 12 risk: SPY, QQQ, IWM, VGK, EWJ, VWO, VNQ, GSG, GLD, TLT, HYG, LQD; top 6 by score | defense share 0%, 50%, 100% for 0, 1, 2 negative canaries | the top score of SHY, IEF, LQD takes the defense share |

Benchmarks: SPY (100%, monthly rebalance) and 60/40 SPY/IEF (monthly rebalance).

Ties are broken by listing order in `rules.py` (first listed wins).

## Cross-check against the original papers

The primary papers (SSRN 4346906 HAA, SSRN 4166845 BAA, SSRN 3212862 DAA) were
not retrievable from this environment. The cross-check below uses secondary
sources only (community implementations and a broker-style summary). It is a
consistency check, not a primary-source verification.

| Item | Rule text used (Quantus) | Secondary source | Difference |
|---|---|---|---|
| HAA canary, attack set, defense pair | TIP; eight attack ETFs; BIL/IEF | A community implementation lists the same eight attack ETFs and BIL/IEF defense | none found |
| HAA top-4 filter | Negative mean momentum moves the selected asset's 25% to defense | A community note describes the same zero/negative filter | none found |
| BAA-G12 canaries | SPY, VWO, VEA, BND | A forum post lists SPY, EFA, EEM, AGG | **differs**; we use the Quantus set, which is the rule under test |
| BAA-G12 attack set | includes VWO, excludes EEM | Same forum post's balanced list includes EEM, not VWO | **differs** (same cause) |
| BAA-G12 defense set | TIP, DBC, GLD, IEF, TLT, LQD, HYG | Same forum post lists TIP, DBC, BIL, IEF, TLT, LQD, AGG | **differs**: GLD and HYG vs BIL and AGG; BIL is the swap target in our rule |
| DAA canaries | VWO, BND | Secondary summaries name VWO and BND | none found |
| DAA risk set | 12 ETFs as above | not independently checked | open |

A reader who wants the published BAA-G12 variant rather than the Quantus
variant needs the primary SSRN text. That is a new manifest version and a new
look, not a change to this run.

## Timing and costs

- Signal: the last trading day of each month (primary) or two trading days
  before it (sensitivity). Only closes up to the signal session are read.
- Trade: the next trading session's close after the signal. Between trades the
  holdings drift with prices. No same-bar fills.
- Cost: `bp / 10000 * sum |w_new - w_drift|` of the pre-trade value, at 30 bp
  (primary) and 10 bp (secondary). The initial purchase of a window pays the
  cost too. No slippage beyond the bp cost.
- Turnover: the mean over non-initial rebalances of `sum |w_new - w_drift|`,
  times 12. This counts buys plus sells.

## Data

- Source: yfinance `download(auto_adjust=True)`, Close. The field is adjusted
  for splits and dividends, an approximate total-return series. This is
  acceptable for exploration per the brief, and the basis is recorded in each
  result.
- Raw prices are written under `--data-dir` (default
  `~/.cache/auto-trader-research/us-etf-taa`). The directory must be outside
  the repository; the code refuses otherwise. A sidecar JSON records the fetch
  time (UTC), yfinance and pandas versions, the request, row counts and the
  file sha256. A cache is verified against its sha256 before use.
- Pre-inception periods are excluded, not proxied. A rule starts on the first
  rebalance whose 12 prior month-ends and signal session all have prices for
  every ticker in the rule. Missing prices after inception raise an error and
  are never filled.
- The ETF list is fixed by ticker, so there is no selection on survival.
  Inception dates limit the start: the common start of the four rules is
  2008-08-01 (VEA and BND first traded in 2007).

## Windows and look protocol

| Window | Requested range | Use |
|---|---|---|
| exploration | common start to 2020-12-31 | sanity checks; no parameter is chosen from it (none exists) |
| test | 2021-01-01 to 2024-12-31 | opened only after the manifest is sealed and a look is counted |

Each window starts from cash on its first session at or after the requested
start, and holds until its last session. Prices are sliced to the window end
before any computation, so the exploration run never reads 2021 onward. The
last holding is truncated at the window end, not extended.

Every test look increments `k` in `research/experiments/registry.json`. The
report cites the manifest hash and carries exactly one look marker.

## Pass criterion (pre-registered)

- Primary: test-window CAGR at 30 bp minus SPY passive CAGR at 30 bp, same
  window, same engine. A rule passes if the difference is greater than 0.
- Reported, not decisive: CAGR at 10 bp, max drawdown, worst calendar year,
  turnover, excess over 60/40 SPY/IEF, and the signal-day variant (two
  sessions before month-end).
- No p-value is used. The family is the four rules.

## Run

```sh
uv run python -m research.us_etf_taa.run fetch --label explore --start 2007-01-01 --end 2021-01-01
uv run python -m research.us_etf_taa.run evaluate --label explore --window exploration --out ~/.cache/auto-trader-research/us-etf-taa/results-explore.json
uv run python -m research.us_etf_taa.run fetch --label main --start 2007-01-01 --end 2025-01-01
uv run python -m research.us_etf_taa.run evaluate --label main --window test --out ~/.cache/auto-trader-research/us-etf-taa/results-test.json
uv run python -m research.us_etf_taa.run render --results ~/.cache/auto-trader-research/us-etf-taa/results-test.json --manifest-sha <sha> --look yes
```

Tests (synthetic fixtures, no network):

```sh
uv run pytest tests/research/us_etf_taa -q
```

## Follow-up note (conditional, not implemented)

If a rule passes the pre-registered criterion, the proposed next step is one
Alpaca Paper monthly round trip: one signal, one next-session order, no
scheduler. This repository does not implement orders for this study.
