# hk 7301: USD-M Carver EWMAC baseline vs TREND-TSMOM (exploration)

Experiment-Manifest-Sha256: ecfb9f67893781ec0516d3c98f0776230e46795b58351b799af0a7f56bfe8cf4
Experiment-Test-Look: no

Status: exploration, k = 0, no test-set look. The numbers below describe one
fixed run on the verified complete-data window. They are not a verdict on any
strategy, and nothing here authorises an order, a live change or a schedule.

## Question

On the same four USD-M contracts, the same risk budget and the same costs, how
do three rules compare after fees, slippage and funding?

1. `v1-ewmac-fixed`: Carver EWMAC 16/64 at fixed per-symbol risk.
2. `v2-ewmac-voltarget`: the same forecast with volatility-targeted size.
3. `v3-trend-l60`: the existing TREND-TSMOM rule, re-expressed on daily closes.

Symbols: BTCUSDT, ETHUSDT, SOLUSDT, XRPUSDT.

## Window and the amendment

The pre-registered window (manifest v1) was 2020-10-01 to 2024-12-31. The
fail-closed loader refused it, so the run is recorded as unverified and gives no
returns (`archive gap` below). Manifest v2 moved the window to the longest span
where every series is complete for all four symbols, 2023-02-25 to 2024-12-31,
and fixed the funding timestamp rule. The amendment was made before any
performance output existed (commits `a545600ba`, then the code commit
`790d92051`).

The 256-day warm-up sits inside that window, so trading starts on 2023-11-08.
Manifest v2's prose says 2023-11-17. That date is wrong and the registered
parameters are not. The engine uses 256 days from 2023-02-25. No result depends
on the 9-day difference because the warm-up is fixed.

The sealed 2025+ corpus was not read. The engine refuses any window that ends
after 2025-01-01.

### Archive gaps (verified against the archive, 2026-11-29)

All files are CHECKSUM-verified. The gaps are in the archive, not in the code.

| series | gap (UTC, hourly bars missing) |
|---|---|
| trade klines SOLUSDT, XRPUSDT | 2022-02-26..28 (72 h); 2022-04-01..02 (48 h) |
| mark klines BTCUSDT | 2021-07-01 (24 h); 2021-07-24..27 (96 h); 2022-07-31 (24 h); 2022-10-02 (24 h); 2023-02-24 (24 h) |
| mark klines ETHUSDT | 2022-10-02 (24 h); 2023-02-24 (24 h) |
| mark klines SOLUSDT, XRPUSDT | 2021-07-01; 2021-07-24..27; 2022-10-02; 2023-02-24 |

The raw inventory is `archive-gap-inventory.json` under the artifact root (see
Reproduce). Funding settlements have no gap above 8 hours once timestamps are
snapped to the hour (max jitter 47 ms). The longest complete span is 2023-02-25
to 2024-12-31, 676 days.

## Method

**Data.** Trade-price 1h klines, mark-price 1h klines and funding rates for each
symbol, read through `research/binance_archive` (USD-M monthly archives, 276
CHECKSUM-verified shards for the window). Trade price drives P&L and signals.
Mark price values funding only. Funding is kept as its own series.

**Signals.** Decisions use the close of the previous UTC day only (causal; a
test checks that changing later closes leaves earlier forecasts unchanged).

- v1/v2: EWMAC = EWMA(16) − EWMA(64) on daily closes, divided by price
  volatility (close × EWM daily sigma, span 36). A causal forecast scalar makes
  the mean absolute forecast 10. Forecasts are capped at ±20.
- v3: sign of `close_(t-1) / close_(t-61) − 1`. Size uses the TREND volatility
  estimator (span 20, 20 returns, annualised by √365).

**Sizing and risk budget.** Each symbol's allocation is W = 0.25 of equity. This
equals TREND's 60/240 leg cap, so the three rules share one nominal allocation.
Exposure is capped at ±2W for v1 and v2, and v3 never exceeds W.

- v1: exposure = W × forecast/10.
- v2: exposure = W × forecast/10 × 0.60 / σ_ann. Here σ_ann is the annualised
  daily vol, so an asset with σ_ann = 0.60 gets the same ex-ante risk as v1.
- v3: size = W × min(1, 0.60/σ̂). Concurrency ≤ 4, gross ≤ 1.0 of equity, one
  position per symbol.

**Execution and costs.** Taker fee 0.05% per side on traded notional, plus 2 bps
slippage per side. v1 and v2 rebalance at the 00:00 UTC open. v3 evaluates
every 4 hours, as the TREND tick does.

**v3 rule details (re-expression, not an import).** Exit order: hard stop, then
signal flip, then 30-day time exit. The stop is 10% from entry and is tested on
1h trade lows or highs; a gap through the stop fills at the bar open. After a
time exit the same-hour entry is taken again while the signal holds, as the
executor does. The kill switch latches when two consecutive exits in one UTC day
are both hard stops, and blocks entries until the day ends.

**Funding.** At each settlement hour, payment = −quantity × mark_open × rate on
the quantity held before any change in that hour (longs pay a positive rate).

**Metrics.** Net return = end equity / start − 1 (capital starts at 1.0 on the
first trading day). CAGR, Sharpe of daily equity returns (√365), maximum drawdown
of daily equity, and turnover = traded notional / mean equity over the period.
Funding share = funding / (|trade P&L| + |funding|); negative means funding was a
net cost.

## Results (verified window, 420 trading days, 2023-11-08 to 2024-12-31)

Full window, as fractions of starting capital:

| variant | net | CAGR | max DD | Sharpe | trade P&L | funding | fees | slippage | turnover (× mean equity) | funding share |
|---|---|---|---|---|---|---|---|---|---|---|
| v1-ewmac-fixed | +66.7% | +55.9% | −61.5% | 0.97 | +100.9% | −30.1% | 2.9% | 1.2% | 37.2 | −0.23 |
| v2-ewmac-voltarget | +27.2% | +23.3% | −58.2% | 0.65 | +52.1% | −21.2% | 2.6% | 1.1% | 37.0 | −0.29 |
| v3-trend-l60 | +14.2% | +12.3% | −53.8% | 0.48 | +30.5% | −11.2% | 3.6% | 1.4% | 68.2 | −0.27 |

Per UTC year. 2023 is partial (54 trading days) and 2024 is full (366 days).

| variant | year | net | trade P&L | funding | fees | max DD (year) | turnover | funding share |
|---|---|---|---|---|---|---|---|---|
| v1-ewmac-fixed | 2023 | +62.0% | +69.5% | −7.0% | 0.4% | −21.1% | 5.6 | −0.09 |
| v1-ewmac-fixed | 2024 | +2.9% | +31.4% | −23.1% | 2.6% | −61.5% | 31.7 | −0.42 |
| v2-ewmac-voltarget | 2023 | +38.3% | +44.3% | −5.6% | 0.3% | −15.3% | 5.2 | −0.11 |
| v2-ewmac-voltarget | 2024 | −8.0% | +7.8% | −15.7% | 2.3% | −58.2% | 31.9 | −0.67 |
| v3-trend-l60 | 2023 | +16.8% | +20.1% | −3.0% | 0.2% | −10.2% | 3.9 | −0.13 |
| v3-trend-l60 | 2024 | −2.2% | +10.4% | −8.2% | 3.4% | −53.8% | 64.4 | −0.44 |

Per symbol over the full window, trade P&L and funding as fractions of capital:

| symbol | v1 trade / funding | v2 trade / funding | v3 trade / funding |
|---|---|---|---|
| BTCUSDT | +29.7% / −9.0% | +29.1% / −7.8% | +14.0% / −3.3% |
| ETHUSDT | −0.4% / −8.3% | +4.3% / −6.9% | +14.9% / −3.5% |
| SOLUSDT | +49.1% / −10.3% | +29.6% / −6.0% | −0.5% / −3.2% |
| XRPUSDT | +22.5% / −2.4% | −10.8% / −0.6% | +2.0% / −1.2% |

Mark-to-trade basis (|mark/trade − 1|, hourly): mean 0.6 bp (BTCUSDT),
0.7 bp (ETHUSDT), 1.4 bp (SOLUSDT), 1.3 bp (XRPUSDT); largest single-hour basis
28 to 56 bp. Funding was valued on mark, so the basis is small next to the
funding levels.

v3 event counts over the window: 168 entries, 45 hard stops, 96 signal flips,
23 time exits. Average gross exposure after warm-up: v1 0.76, v2 0.69, v3 0.58.

## Reading the numbers (not a verdict)

- Funding was a net cost in every variant and every year, because the rates
  were positive while these positions were mostly long. It is the largest cost
  after trade P&L in every variant.
- Volatility targeting (v2 against v1) cut both return and drawdown here. The
  daily turnover is high for both (about 37 times mean equity over the window).
  No position buffer was applied, so the turnover is the rule's raw turnover;
  a buffer would reduce it and was not tested.
- v3 earned less but reached a shallower 2023 drawdown. Its 2024 drawdown was
  about as deep as v1 and v2, and its turnover and fees were the highest.
- Every variant has a drawdown of more than 50%. The four-symbol gross exposure
  reaches about 2×, and this window contains the 2024 drawdowns.
- The sample is 420 trading days with one partial year. The rules cannot be
  ranked on this, and no per-year difference is significant.

## Limitations

- Exploration only. k = 0. The result is not a confirmation and is not sealed.
- The pre-registered 2020-10-01 to 2024-12-31 window produced no returns; the
  verified window is the only performance output.
- v3 is re-expressed on daily closes, not the 4-hour bars the executor uses.
  Stops use 1-hour trade bars, not the 1-minute watch, so the stop fills are
  coarser than live. The volatility estimate follows the executor's 21-close
  formula on daily closes.
- Slippage is a flat 2 bps per side, with no sensitivity run. Fees use the
  taker rate for every fill.
- No pysystemtrade cross-check was run (optional, not needed for the baseline).
- No 2025+ data was read.

## Reproduce

Artifacts are outside the git checkout, under
`/home/mgh3326/work/herdr-artifacts/hk7301-usdm-carver/`:

- `archive/`: CHECKSUM-verified shards and `binance/manifest.jsonl`.
- `archive-gap-inventory.json`: the gap inventory.
- `full-window-2020-10/unverified.json`: the pre-registered window, unverified.
- `verified-2023-02/`: `summary.json` (code SHA `790d92051`, input hash
  `1228dceecf61…`, run at 2026-11-29T08:04Z, summary sha256
  `0aec7c021f8d…`), per-variant daily CSVs.

Commands (run from the checkout):

```bash
uv run python -m research.usdm_trend_baseline fetch --root "$ARCHIVE"
uv run python -m research.usdm_trend_baseline inventory --root "$ARCHIVE"
uv run python -m research.usdm_trend_baseline run --root "$ARCHIVE" --out "$OUT/verified-2023-02"
```

The numbers are deterministic: a rerun from the same commit gave identical
numbers. The `summary.json` file hash changes with `run_at_utc`, so the hash
above identifies this file only.
