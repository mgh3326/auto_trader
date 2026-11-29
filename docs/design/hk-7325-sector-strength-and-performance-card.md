# hk 7325 — Sector strength and performance card

## Sector strength view

The `/invest` sector table is a descriptive projection of Auto Trader's stored
daily candles and `symbol_sectors` mapping. It does not use Quantus or
TradingView values to score sectors. Those products may be shown as references
in later work, never as the verdict.

- Members are active KR universe symbols and active US common stocks with a
  sector mapping. KR uses KRX bars; US uses its stored daily bars and adjusted
  close when available. US is served only when at least 75% of eligible common
  stocks are mapped and at least three sectors are present. KR requires 60%
  mapped coverage. Each period and breadth value also requires usable data for
  at least 70% of the sector's members.
- A sector's period return is the arithmetic mean of its members' individual
  close-to-close returns (equal weight). 1w/1m/3m/6m/1y use 5/21/63/126/252
  exchange sessions. YTD compares the latest close with the last close before
  the current calendar year. An unavailable input is null with a reason; it is
  never converted to zero.
- Strength score is the weighted average of cross-sector percentile ranks for
  equal-weight 1m, 3m, 6m and 1y returns, with weights 15%, 25%, 30% and 30%.
  Percentile is `100 * (count(lower) + 0.5 * (count(equal) - 1)) / (horizon_sector_count - 1)`;
  the score is 0–100 and higher means stronger relative performance. A score
  needs valid values for all four horizons and at least three mapped sectors.
- Rank change compares today's rank with the rank 20 exchange sessions earlier.
  Positive means the sector moved up the table. Ranks use descending score;
  ties are ordered by stable sector key. The comparison holds today's sector
  membership mapping fixed because this view has no point-in-time membership
  history. Historical rank is omitted when the lookback does not have all
  required return history.
- Above-50-day share counts members whose latest close is above the simple
  average of their latest 50 closes. It is shown only when 70% of members have
  enough bars. Leaders are the three members with the largest latest-session
  raw close change; ties use symbol order.

All reads run in one repeatable-read, read-only transaction. There is no
provider fetch, lazy-fill, scheduler, strategy evaluation, order path or write.

## Follow-up: measured versus reconstructed performance card

Factortrail owns the card presentation; this note records the follow-up data
contract only. Each series must label every period as **measured** or
**reconstructed/proxy**, and draw a vertical launch-boundary line where the
evidence changes from reconstructed to measured. Never join the two segments
without that visible boundary or present proxy history as live track record.

The card should show the source and date range, measured observation count,
maximum drawdown, Sharpe ratio with its return frequency/risk-free assumption,
and minimum capital required by the strategy's position and cash constraints.
If an input cannot be calculated from AT-owned evidence, display `—` with a
reason. External Quantus/TradingView figures are comparison references only.
Any future strategy comparison or test-window read must be pre-registered in
`research/experiments/registry.json` first; this UI task reads no test window and
makes no performance claim.
