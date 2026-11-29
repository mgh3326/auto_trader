# hk 7323: US close momentum exploration

Unlike the closed ORB study, this entry uses the sign of the prior-close-to-15:30 ET move and enters at the 15:30 bar open; it does not wait for an opening-range breakout or a next-bar entry. The diagnostic exit is the 15:59 bar close at 16:00 ET. ORB hk 7245 remains closed negative and is not revived.

Experiment-Manifest-Sha256: 2306aea544191844e66cdd00948389f02c59caabc6903c9d8357d48f319bd3fe
Experiment-Test-Look: no

## Registered question and scope

The registered hypothesis asks whether the previous XNYS regular close to the 15:30 bar open return predicts the following 30-minute return, and whether the directional association is stronger when the absolute feature return is at least 1.00%. The comparison is limited to SPY and QQQ in the AT Alpaca SIP corpus. The source corpus is survivor-biased; this study makes no market-wide claim. Quantus and TradingView figures are references, never verdict evidence.

The manifest is registered as `HK-7323-us-close-momentum`, version 6, with `k=0` and no test looks. 2016-01-04 through 2024-12-31 is an exploration window. 2025+ remains sealed and will not be fetched or opened by this task.

Rule A takes the sign of the prior-close-to-15:30 return (long for positive, short for negative), enters at the 15:30 bar open, and exits at the 15:59 bar close. A zero feature is a counted non-entry day. Costs are 0, 2 and 5 bp round trip. Days with missing close-window bars or a missing prior regular close stay unknown and are counted by reason; no price is forward-filled.

Rule B would condition A on a point-in-time leveraged-ETF rebalancing direction derived from public AUM data. No such AUM series is present in this authorized AT data set, so B is marked `not_evaluated`. Rule C would be a frozen price-only filter matched to B's active-session count and directional exposure; because B has no measured exposure, C is also `not_evaluated`. The AUM variable is omitted in this registered version rather than imputed.

## Fetch and run

The design session runs the fetch after merge, with its authorized Alpaca data credentials available to the process as `ALPACA_DATA_API_KEY_ID` and `ALPACA_DATA_API_SECRET_KEY`. Do not put the credential values in this repository. The fetcher calls `research.orb_replay.fetch` against Alpaca SIP at 1-minute resolution, raw adjustment, and the half-open ET interval `[15:00, 16:00)` for each XNYS session. This retrieves bar starts 15:00 through 15:59. Early-close sessions are incomplete for this rule, and the next session's prior close is unknown when that prior close was not captured.

```bash
uv run python -m research.us_close_momentum fetch \
  --start 2016-01-04 \
  --end 2024-12-31 \
  --out ~/work/at-research/us-close-momentum/bars.jsonl

uv run python -m research.us_close_momentum run \
  --bars ~/work/at-research/us-close-momentum/bars.jsonl \
  --out ~/work/at-research/us-close-momentum/exploration.md
```

Both commands refuse outputs inside the repository. `fetch` checks the registered manifest before reading credentials or contacting Alpaca, and it refuses dates outside the registered exploration window. The JSONL corpus and report stay outside the repository. The machine-readable report is written beside the Markdown report as `exploration.json`.

## Exploration status

**Not run in this PR.** The design session will fetch and run the registered 2016–2024 exploration after merge. This document therefore contains no market metrics or verdict. The run command reports counts, the directional hit rate, mean net basis points at each cost, and the same mean for the predeclared large-move subset. It also reports incomplete-session reasons, paired SPY/QQQ coverage, and keeps B/C explicitly unevaluated. No test look is opened by this exploration, so `k` remains zero.

No order path, runtime strategy, or scheduler is connected to this research package.
