# TradingView mirrors of AT rules (hk 7914)

The operator's TradingView subscription can backtest hypotheses that AT already
implements. This directory holds one Pine v6 strategy per AT rule and a tool
that compares a TradingView trade export with an AT replay of the same rule on
the same bars.

TradingView `strategy.*` results are **backtester simulation (virtual fills)**.
They are never broker fills, never appear in an AT ledger, and are not evidence
that a rule works. They exist to show how one rule behaves on a chart and to
measure where Pine and AT disagree.

| File | AT rule | AT source |
|---|---|---|
| `pine/level_plan_v1.pine` | `level-plan-v1` | `app/services/level_plans/rules.py`, `app/services/level_plans/vocabulary.py` |
| `pine/trend_tsmom_v1.pine` | `TREND-TSMOM-v1` | `app/services/brokers/binance/trend/{strategy,constants,sizing}.py` |
| `pine/rsi_band_reentry.pine` | Upbit pullback family (RSI band re-entry, hk 7255) | `app/services/upbit_krw_strategy/{signals,exits,constants}.py` |
| `compare_exports.py` | replay + export comparison | the same modules, no reimplementation |

Nothing here opens a database, calls a broker, sends an order, reads a clock or
registers a schedule. The comparison reads two CSV files the caller provides.

## Running a strategy in TradingView

1. Open the chart for the instrument and timeframe in the table below and set
   the chart timezone to **UTC** (the TREND rule needs UTC-aligned 4h bars;
   daily bars are exchange-local either way).
2. Pine Editor → **Open** → paste the whole `.pine` file → **Add to chart**.
3. Check the inputs: their defaults are the AT constants in the file header.
   Leave them unless you are deliberately testing a different rule.
4. Strategy Tester → Properties: commission `0` and slippage `0` (the AT replay
   is gross; a non-zero commission shows up as a P&L delta, not a price delta).
5. Set the date range in the Strategy Tester to the same window you export bars
   for, then **Export → List of trades** (CSV).

| Rule | Chart timeframe | Symbol examples |
|---|---|---|
| level plan | 1 day (or the market's daily session bar) | KR: `KRX:005930`, `KRX:000660`, `KRX:105560`; US: `AMEX:SPY`, `NASDAQ:QQQ`, `NASDAQ:NVDA` |
| TREND-TSMOM | 4 h | `BINANCE:BTCUSDT.P` (the AT runner trades the USDT-M perpetual) |
| RSI band | 1 day | crypto: `UPBIT:BTCKRW`, `UPBIT:ETHKRW`, `UPBIT:XRPKRW` |

The RSI band rule is crypto-only in AT (its R60 window needs one close per
calendar day with no gap).

## Export CSV contract

The comparison accepts the Strategy Tester "List of trades" CSV as exported
today. Headers are checked closed — anything unknown aborts with a message:

- required: `Trade #`, `Type`, `Signal`, and one date column (`Date and time`,
  `Date/Time` or `Date time`);
- required: exactly one `Price <CURRENCY>` column;
- optional: `Contracts` or `Position size (qty)`, `Profit <CURRENCY>`,
  `Profit %`, `Cum. Profit <CURRENCY>`, `Cum. Profit %`, `Run-up <CURRENCY>`,
  `Run-up %`, `Drawdown <CURRENCY>`, `Drawdown %`, `Position size`,
  `Position value [<CURRENCY>]`;
- `Type` must be one of `Entry long`, `Exit long`, `Entry short`, `Exit short`,
  each exit pairs with the open entry of the same side.

TradingView writes dates without an offset. Pass `--export-tz` with an IANA zone
(`Asia/Seoul`, `America/New_York`) or `UTC` for those files.

## Bars CSV

The caller exports the same instrument, timeframe and window to a CSV with a
strict header: `time,open,high,low,close[,volume]`. `time` is the **bar end**
(close) with an explicit timezone (ISO 8601, e.g. `2026-11-30T00:00:00+00:00`),
rows strictly ascending. The comparison never reads a database: produce this
file from whatever bar source you trust for the window.

## Comparing

```
uv run python -m research.tradingview.compare_exports \
    --rule trend_tsmom --symbol BTCUSDT \
    --bars btcusdt_4h.csv --export "BTCUSDT.P 4h trades.csv" --export-tz UTC
```

`--rule level_plan` needs `--market kr|kr_nxt|us|us_day|upbit|binance` and
optionally `--budget` (quote currency). `--tolerance` is the absolute price
difference tolerated before a pair counts as a price mismatch (default `0`, so
any difference is reported).

The command prints a short human summary and then **one JSON line**, which is
always the last stdout line. `mismatches` is `missing_in_export +
extra_in_export + price_mismatches`; `trades[]` carries the per-pair entry/exit
price deltas, time deltas and P&L delta. Exit code is `0` whenever a comparison
ran (diffs or not) and `2` for an input/contract error, which also prints the
JSON error line.

### Replay execution model

Both sides must be read with the same assumptions; the Pine files implement the
same model and their headers say so.

- **Level plan**: the plan is rebuilt at every bar close while flat. Its resting
  limit buy is filled at the limit, or at the bar's open when the open is better.
  The stop and target become active on the bar after the fill; if one bar touches
  both, the stop is taken (conservative) and the trade is noted
  `same_bar_stop_and_target`. No fee or slippage.
- **TREND-TSMOM**: the signal, entries, flips and the 30-day time exit happen at
  the 4h close. The hard stop is a resting stop checked from the bar after
  entry; a bar that stopped or timed out a position does not re-enter on its own
  close. Size is the AT volatility target (`60 × min(1, 0.60/σ̂)`).
- **RSI band**: entry at the daily close when `evaluate_pullback` fires; the
  intrabar 10% hard stop; `evaluate_exit` trend exit and 30-bar time stop at the
  close; the AT 8-bar re-entry ban after a stop or a −4.5% exit.

Open positions at the end of the window are counted (`at_open_positions_at_end`)
and not compared: the export lists closed trades only.

## Known differences to expect

- **Tick rounding**: Pine rounds to `syminfo.mintick`; AT uses the venue tick
  table (KRX table, Upbit KRW table, cents for US, six significant digits for
  Binance). A level can differ by under one tick, so use `--tolerance` of one
  tick when comparing those markets.
- **Intrabar resolution**: TradingView resolves same-bar stop/target and
  gap fills with its own bar-magnifier assumptions. The replay documents its
  own rule above; small exit-price deltas are normal and are the signal to look
  at, not a bug to hide.
- **RSI seeding**: the Pine loop reproduces AT's zero-seeded Wilder averages
  over the 61-close window; `ta.rsi` would not.
- **Ladder**: the Upbit take-profit ladder (+2/+4/+6% rungs) is an execution
  layer in AT, not part of the band re-entry signal, and is not mirrored.
- **Exports are user runs**: a different input, date range, commission or chart
  timezone changes the export. Compare a window you also exported bars for.

## Tests

```
uv run pytest tests/research/tradingview -q
```
