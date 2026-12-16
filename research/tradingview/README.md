# TradingView mirrors of AT rules (hk 7914)

The operator's TradingView subscription can backtest hypotheses that AT already
implements. This directory holds one Pine v6 strategy per mirrored AT rule, a
chart-only practice overlay indicator, and a tool that compares a TradingView
trade export with an AT replay of the same rule on the same bars.

TradingView `strategy.*` results are **backtester simulation (virtual fills)**.
They are never broker fills, never appear in an AT ledger, and are not evidence
that a rule works. They exist to show how one rule behaves on a chart and to
measure where Pine and AT disagree.

| File | AT rule | AT source |
|---|---|---|
| `pine/level_plan_v1.pine` | `level-plan-v1` | `app/services/level_plans/rules.py`, `app/services/level_plans/vocabulary.py` |
| `pine/trend_tsmom_v1.pine` | `TREND-TSMOM-v1` | `app/services/brokers/binance/trend/{strategy,constants,sizing}.py` |
| `pine/rsi_band_reentry.pine` | Upbit pullback family (RSI band re-entry, hk 7255) | `app/services/upbit_krw_strategy/{signals,exits,constants}.py` |
| `pine/kr_swing_200d.pine` | `kr-swing-200d-v1` (hk 8230, KR 200-session breakout swing) | `research/kr_swing/{config,signals,outcomes}.py` |
| `pine/upbit_support_ladder.pine` | `upbit-support-ladder-v1` (hk 8590, Upbit dip support-ladder arms a/b/d; 15m chart, Bar Magnifier on) | `research/upbit_support_ladder/{config,events,arms}.py` |
| `pine/practice_overlay.pine` | practice evidence overlay indicator (no orders, no backtest) | none; chart-only drawing rules |
| `compare_exports.py` | replay + export comparison | the same modules, no reimplementation |

Nothing here opens a database, calls a broker, sends an order, reads a clock or
registers a schedule. The comparison reads two CSV files the caller provides.

## Running a strategy in TradingView

1. Open the chart for the instrument and timeframe in the table below and set
   the chart timezone to **UTC** (the TREND rule needs UTC-aligned 4h bars;
   daily bars are exchange-local either way).
2. Pine Editor → **Open** → paste the whole `.pine` file → **Add to chart**.
3. Check the inputs: their defaults are the AT constants in the file header.
   Leave them unless you are deliberately testing a different rule. For the
   level plan also set **AT market** to the replay's `--market`; its budget and
   minimum notional then default to AT's per-market values
   (`DEFAULT_BUDGET`, the Upbit 5,000 KRW floor, the Binance 5 USDT floor).
   Override either input explicitly if the comparison runs with `--budget`.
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

## Practice overlay with Bar Replay

`pine/practice_overlay.pine` is an **indicator**, not a strategy. It places no
orders and has no broker, database, webhook, scheduler or ledger path. Use it as
a chart checklist while stepping through Bar Replay:

1. Open the instrument and timeframe you want to practise, then paste the whole
   file in Pine Editor and choose **Add to chart**.
2. Open **Bar Replay**, choose the starting bar, and step forward one bar at a
   time. New structure, order-block, gap and fakeout drawings appear only after
   the chart bar that confirms them. A drawing can be anchored at the candle
   that formed the pattern, but it is not created before confirmation.
3. Read the small table at the top right before planning the trade. The first
   row is the higher-timeframe state (`up`, `down` or `range`) for the two
   selected timeframes. The evidence row counts the active directional layers
   at the last confirmed close.
4. Set entry, stop and target prices before judging a plan. `0` turns a price
   line off. The table shows reward/risk (`R`) and the break-even win rate for
   each target; an `R` below `1.5` has a red cell.

The overlay uses these plain chart rules:

- Higher-timeframe trend compares the last two confirmed swing highs and lows:
  higher highs plus higher lows is `up`; lower highs plus lower lows is `down`;
  anything else is `range`. Higher-timeframe values come from the previous
  closed higher-timeframe bar using the `[1]` shift with `lookahead_on`.
- A structure level is a confirmed swing high or low. A close through it turns
  its line grey; the line is kept until it falls outside the retained last-N
  levels.
- A bullish order block is the body of a bearish candle when the next candle
  closes above that candle's open; the bearish version is mirrored. A
  fair-value gap is the three-bar gap between the first bar's extreme and the
  third bar's opposite extreme. A zone is treated as mitigated when a later
  confirmed bar's range first re-enters it, and mitigated zones are removed.
- A one-bar fakeout starts inside a level, trades beyond it and closes back
  inside on the same bar. A two-bar fakeout closes beyond the level and closes
  back inside on the next bar.
- Evidence direction `Auto` uses the entry/stop direction when both are set;
  otherwise it uses the first non-range higher-timeframe state. The count is
  directional: for a long it checks bullish order blocks/gaps, nearby support
  and higher-timeframe `up` states; short flips those checks. Each enabled
  order-block, gap, structure and distinct higher-timeframe layer counts once.
- `R` is reward divided by risk in the direction implied by entry and stop.
  The break-even win rate is `100 / (1 + R)` before costs. A target on the
  wrong side can produce a negative `R`, which is shown rather than hidden.

### Practice overlay inputs

| Input | Default | Meaning |
|---|---:|---|
| Show HTF trend | on | draw the higher-timeframe trend cells |
| HTF 1 / HTF 2 | `D` / `W` | higher timeframes used for trend and evidence |
| HTF pivot bars each side | `2` | confirmation width for higher-timeframe swings |
| Show structure levels | on | draw confirmed swing highs/lows |
| Structure pivot bars each side | `2` | confirmation width for chart-timeframe swings |
| Levels per side | `5` | retained highs and lows separately; maximum `5` |
| At-level tolerance % | `0.10` | distance from an unbroken level that counts as “at level” |
| Show order blocks | on | draw unmitigated order-block bodies |
| Order blocks per side | `5` | retained bullish and bearish blocks separately; maximum `5` |
| Show fair-value gaps | on | draw unmitigated three-bar gaps |
| FVGs per side | `5` | retained bullish and bearish gaps separately; maximum `5` |
| Show fakeout markers | on | draw one-bar and two-bar fakeout markers |
| Show evidence count | on | show the active directional evidence count |
| Evidence direction | `Auto` | `Auto`, `Long` or `Short` |
| Show trade plan | on | draw plan price lines and show plan R cells |
| Entry / Stop / Target 1 / Target 2 | `0` | plan prices; `0` disables that line |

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
- `Type` must be one of `Entry long`, `Exit long`, `Entry short`, `Exit short`.
  Rows are paired by their consecutive `Trade #`: an entry must be followed by
  its exit of the same side and the exit cannot precede the entry. A file that
  ends on an entry is reported as an open export trade, never fabricated into a
  round trip. Monetary P&L comes only from `Profit <CURRENCY>`; `Profit %` is
  never read as cash.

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
any difference is reported). A pair is only formed with the nearest unused
export trade of the same side whose entry is within `--match-window-days`
(default 7); anything outside stays unmatched (missing + extra). A matched pair
whose entry or exit differs by more than `--time-tolerance-seconds` (default
one day, which absorbs a chart timezone or bar-open/bar-close label) is a
`time_mismatch`.

The command prints a short human summary and then **one JSON line**, which is
always the last stdout line. `mismatches` is `missing_in_export +
extra_in_export + price_mismatches + time_mismatches`; `trades[]` carries the
per-pair entry/exit price deltas, time deltas and P&L delta. Exit code is `0` whenever a comparison
ran (diffs or not) and `2` for an input/contract error, which also prints the
JSON error line.

### Replay execution model

Both sides must be read with the same assumptions; the Pine files implement the
same model and their headers say so.

- **Level plan**: one plan is placed at a flat bar close and its limit buy stays
  live until the plan's `valid_until` (5 equity sessions / 3 crypto days); it is
  never re-priced by an intervening bar. It fills at the limit, or at the bar's
  open when the open is better. At the expiry close an unfilled plan is
  cancelled and the same close builds the next plan. The stop and target become
  active on the bar after the fill; if one bar touches both, the stop is taken
  (conservative) and the trade is noted `same_bar_stop_and_target`. No fee or
  slippage.
- **TREND-TSMOM**: the signal, entries, flips and the 30-day time exit happen at
  the 4h close. The hard stop is a resting stop checked from the bar after
  entry; a bar that stopped or timed out a position does not re-enter on its own
  close. Size is the AT volatility target (`60 × min(1, 0.60/σ̂)`).
- **RSI band**: entry at the daily close when `evaluate_pullback` fires and the
  AT 50,000 KRW entry-notional floor is met; the intrabar 10% hard stop;
  `evaluate_exit` trend exit and 30-bar time stop at the close (judged on every
  bar, including after a missing calendar day, where the trend input is
  unverified); re-entry allowed at exit time + 8 days after a stop or a −4.5%
  exit.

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
