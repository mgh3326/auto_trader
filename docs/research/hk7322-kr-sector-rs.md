# hk 7322 — KR sector relative-strength pre-filter

**Goal:** determine whether a point-in-time sector relative-strength pre-filter improves the fixed KR opening-window candidate stream, compared with all candidates and a price-only control with the same entry count. This is research only; it does not alter the live gate or create orders or scheduled work.

Status: draft, `k = 0`. Manifest: `research/experiments/manifests/hk-7322-kr-sector-rs.json` (version 4; registered before any AT data read).

## Pre-registration

- **Market and data:** KRX regular-session one-minute bars from `research.kr_candles_1m`; daily closes from `public.kr_candles_1d`; membership from `public.kr_symbol_universe.sector_id` joined to `public.symbol_sectors`. The run is read-only. Daily lookback starts 260 days before the registered window; every bar/outcome upper bound and every session stays inside 2024, so the final window session has no next-session outcome.
- **Decision:** 09:15 KST after the 09:00–09:14 one-minute bars. A daily bar must have a date before the decision day and a non-null `first_received_at` no later than the decision time. A sector assignment must have non-null `sector_updated_at` no later than the decision time. Candidate one-minute bars are known at their bar end; `retrieved_at` is provenance and does not erase a historical bar merely because it was backfilled later. Unknown sector availability is excluded and counted, never imputed.
- **Candidate generator:** reuse `research.kr_disclosure_hold.market.compute_day_features` and `select_candidates` from merged hk 7299. Require all 15 opening bars and their values. Rank complete symbols by summed traded value, descending, then symbol ascending; keep 20. Breakout candidates have the 09:14 close above the high of 09:00–09:04 and positive return relative to that session’s median. Pullback candidates have relative return at or below zero. Each leg is evaluated separately.
- **Sector features:** each assigned member needs 127 known prior daily closes. Member returns are close ratios over 5, 21, 63 and 126 completed XKRX sessions. Breadth is the share whose latest close exceeds the arithmetic mean of the preceding 50 closes. A sector needs at least three members. For each of the four returns and breadth, compute a mid-rank percentile across eligible sectors; the sector score is their equal-weight mean. Rank by score descending, sector id ascending. B retains ranks 1 through `ceil(sector_count / 3)`.
- **A — price only:** every candidate with a valid modeled fill.
- **B — sector filter:** A candidates whose as-of sector is ranked in the top third. Missing sector/rank does not qualify and is reported as unknown coverage.
- **C — matched price-only control:** on each session and leg, remove the same number of filled candidates as B removes, starting with the lowest candidate 15-minute return, then symbol ascending. Thus C matches B’s daily entry count without using sector labels.
- **Fill and cost:** entry at the candidate session’s 09:15 KRX minute-bar high; exit at the next XKRX session’s 15:19 KRX minute-bar low, only when that next session is inside the 2024 design window. The final window session has no modeled exit. Net return is `exit / entry - 1 - 0.004`. Missing or zero-volume entry/exit bars remain explicit non-fills and are not zero-return trades.
- **Evaluation:** daily return is the mean net return of entered names that day, or zero for a no-entry session. Compound over all XKRX sessions, including non-entry days. Report entry counts, mean trade net, compounded net return, maximum drawdown, missing-fill counts and per-year counts for each arm. For candidates excluded by B, report avoided negative net, removed negative signals and missed positive net/winners separately. Also report negative-net signals retained by B.
- **Design and test windows:** 2024-01-02 through 2024-12-31 is mechanics and coverage only and carries no verdict. Historical data from 2025 onward is sealed and must not be read. Any later judged evaluation requires a new frozen prospective window and a registry test-look entry with `k` incremented before its first read; it is opened once and never extended.
- **Unavailable sector history:** if no 2024 decision session has a point-in-time ranked sector, return `sector_features_unavailable` with coverage counts and no A/B/C arm metrics. Do not treat the empty B/C arms as a measured comparison or widen the window to recover data.
- **Cost and tuning:** one fixed round-trip cost of 0.004, one fixed candidate policy, no search and no parameter tuning.

## Evaluation

The pure engine in `research/kr_sector_rs/engine.py` consumes immutable rows and delegates candidate calculation to the merged hk 7299 generator. `data.py` is the sole database boundary; it enforces a single `REPEATABLE READ, READ ONLY` transaction and a 120-second statement timeout, keeps all bar/outcome upper bounds and sessions inside the 2024 window while retaining the 260-day daily lookback, preserves null traded value as unknown, and hashes each ordered input set. The CLI has no test-window option. It refuses a non-draft manifest, any nonzero `k`, an existing output, or a mismatched registered manifest hash. If 2024 has no point-in-time sector coverage, it writes an explicit unavailable status and omits comparative arm metrics.

The read-only command must be run in the pi `at-api` container by the design session. It does not connect to localhost and it does not read credential files:

```bash
docker exec at-api python -m research.kr_sector_rs.cli --window design --out /tmp/hk7322-kr-sector-rs-2024.json
```

First check the plan without touching the database:

```bash
docker exec at-api python -m research.kr_sector_rs.cli --window design --dry-run
```

The JSON artifact is write-once and must remain outside the repository. This task does not run the database command or read any market window.

## Interpretation limits

This comparison describes the recorded AT KRX data and the registered candidate construction only. It does not claim out-of-sample performance, survivorship correction, or availability for periods where first-received timestamps or sector assignments are missing. Quantus and TradingView values may be cited as references but are never verdict inputs. No orders, live gate changes, MCP wiring, or scheduler registration are in scope.

Experiment-Manifest-Sha256: be6bc10c474cc2f7320de4f97b4ceca120e5da2720c7b401e1978f2dfad21cf4
Experiment-Test-Look: no
