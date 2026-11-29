# HK-7315 — KIS mini futures day/night rule study

## Goal and fixed rule

Compare the same long-only mini KOSPI200 futures rule independently in `FUT_DAY` and `FUT_NIGHT`. This is offline research over AT-owned data only. It does not place or reconcile orders.

Rule `sma5_gt_sma20_v1`: at a completed bar close, enter long at the next bar open when the arithmetic mean of the last 5 closes is strictly greater than the arithmetic mean of the last 20 closes and no position is open. Exit at the next bar open after the 5-bar mean is less than or equal to the 20-bar mean. Flatten at the last available session bar close. No shorting, overlapping positions, overnight carry, tuning, or lookahead. Signals and positions reset at every `(session_date, symbol, session_segment)` boundary. Only `FUT_DAY` and `FUT_NIGHT` are scored; `UNKNOWN` is reported separately and excluded.

There is no fitted preprocessing or learned universe. The first 19 bars of each session are indicator warm-up only. Every signal uses completed bars within the same session and contract; no value is carried across a date, segment, or expiry.

## Sizing and score

The strategy risk budget is 1,000,000 KRW per position. A single contract's risk is `abs(entry_price - stop_price) * 50,000 KRW/index_point`; the fixed protective stop is 20.0 index points from entry. Maximum position is one contract. If one contract's risk exceeds the budget, size is zero. The stop is a sizing bound only; this research rule does not simulate intrabar stop execution.

Report each session separately: data status, bars, complete sessions, eligible signals, entries, exits, zero-sized entries, gross points, and net points. Net scoring is pending until an AT-owned, source-backed cost table is pinned; no zero-cost result is to be called net performance. A missing or incomplete session is `UNKNOWN`/insufficient, never filled or interpreted as zero return.

Roll state comes from the stored AT `roll_state`; do not infer front/next from symbol ordering. A carry study is permitted only for front and next contracts with same-time bars and a measured roll cost. Otherwise report `not studied`. This version flattens at each session boundary, so it has no carry position.

## Data and exposure boundary

Read only `research.kr_futures_candles_1m`; timestamps are UTC bar starts. Session labels and `session_date` are the server-derived values. Exclude `UNKNOWN` from scoring. Do not read any sealed 2025-or-later evaluation window. The first PI run in this PR is coverage-only, in a `REPEATABLE READ READ ONLY` transaction with a statement timeout; it does not score returns. Synthetic fixtures are the only local score inputs.

No test look has been opened. `k=0`. Before any later test-window read, append its report and manifest hash to the registry `test_looks`, set `k` to the new length, and commit that accounting first.
