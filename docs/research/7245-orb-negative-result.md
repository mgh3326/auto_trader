# hk 7245 ORB and RVOL family: closed negative

**Verdict: discard: no cell survives 10 bp; QQQ ORB negative even at 0 bp.**

The N=1/N=2 × RVOL family is closed after the 2026 exploration and the
2016–2024 rerun with QQQ. This is a negative research result, not adoption
evidence. No 40-session shadow, validation window, forward seal, or test look
was registered or opened. Effective test-look count is k=0. The 2025+ holdout
was never requested or read. The 85 exploration sessions and 2016–2024 corpus
results remain separate samples.

## Source records and hashes

The source records are the Handoffkeep result notes. Hashes below identify the
canonical note bodies and, where supplied, the external artifact files. The
2016–2024 rerun note does not contain hashes for its external result files or
the per-year hash log; those values are unavailable here and are not inferred.

| Sample | Source record SHA-256 | Result artifact SHA-256 | Other artifact hashes |
|---|---|---|---|
| 2026-06-01..2026-09-30 exploration | `48fa0cf699038a4578911fc3c8a8f2cf7a1918e9abf255edf9215d25385982d3` (`results/2026-11-29/at-hk7245-orb-exploration`) | `result.json`: `8d621e028bf62750e75e62b80641edc9a850c898df5aeefa87d983ae43436880` | `manifest.json`: `763fa762d5da9394a4c7cbeaefba6a9b467789222b9d655305eb68d304a375d2`; `report.md`: `4dc4835d36fe6be35c0ad82c5bec4688550416fd950de11b4b4f7aa021118e17` |
| 2016–2024 rerun with QQQ | `1bf3c37b6e23b3a8c99ea11f8f8478acff1205089cdac119c6d4f45abb554908` (`results/2026-11-29/at-hk7262-rerun-with-qqq`) | Not included in the result note | The note names external `results.json`, `report.md`, and a per-year hash log but supplies no file hashes. |

The 2016–2024 result is based on the survivor-biased stocks-only corpus plus a
separately fetched QQQ window. The earlier corpus-only report is not the QQQ
rerun and must not be substituted for it. The source note says QQQ and SPY
were fetched for 2016–2024 and that 2025+ was never requested.

## Common-session counts and exclusions

| Sample | Scheduled | Common complete | Excluded | Evidence and limits |
|---|---:|---:|---:|---|
| 2026 exploration, both QQQ and NVDA | 85 | 85 | 0 | Exact total is in the result note. All 85 sessions are in 2026; neither symbol had an exclusion. |
| 2016–2024 QQQ + NVDA basket | 2,264 | 2,259 | 5 | The rerun note does not give the annual allocation of the 5 exclusions or their exact dates/reason counts. QQQ is reported with no incomplete rows; NVDA has 5 incomplete sessions. |

The XNYS calendar has 252, 251, 251, 252, 253, 252, 251, 250, and 252
scheduled sessions for 2016 through 2024 respectively (2,264 total). The
source does not identify which calendar years contain the 5 incomplete NVDA
sessions, so annual **common-complete** counts cannot be reported from these
records. The missing per-year split and date-level exclusion list are a source
record gap, not zero exclusions.

The rerun rule classifies an incomplete symbol-session when one or more of the
31 09:30–10:00 bars is missing, a minute is duplicated, or a price is
non-positive/inverted. The result note reports only the combined five-session
NVDA total, not counts by reason. Undefined first-5-minute RVOL during the
initial warmup or after incomplete first-5 bars becomes **no trade** in the
filtered cells; it is not a common-session exclusion.

## Results by cost

### 2026 QQQ/NVDA H1 and H2 exploration

The source note supplies daily-series sample standard deviations, not per-cost
means or confidence intervals. Those unreported values are deliberately not
reconstructed from the standard deviations.

| Round-trip cost | H1 sample SD (bp/day) | H2 sample SD (bp/day) |
|---:|---:|---:|
| 0 bp | 30.6641 | 13.5095 |
| 10 bp | 30.6933 | 14.7350 |
| 25 bp | 31.7692 | 16.7918 |

The library planner applied to the reported 10 bp SDs gives 296 independent
sessions for H1 and 69 for H2 to detect +7 bp/day against the +2 bp/day decision
threshold. The H1 value matches the source note. These are informational
approximations only; no confirmatory end date or window is registered.

### 2016–2024 basket rerun with QQQ

The underlying research report defines its gate at 10 bp: positive 5-session
block-bootstrap 95% lower bound, positive mean in at least 6 of 9 years, and no
single year contributing more than 40% of total bp. No primary or secondary
cell passes all three. The table gives daily mean and 95% bootstrap interval;
trades are unchanged across costs.

| Cell | Trades | 0 bp mean [95% CI] | 10 bp mean [95% CI] | 25 bp mean [95% CI] |
|---|---:|---:|---:|---:|
| N=1, RVOL off | 1,139 | +1.96 [-0.49, +4.37] | -3.08 [-5.52, -0.65] | -10.64 [-13.13, -8.18] |
| N=1, RVOL ≥1.0 | 413 | +0.41 [-1.35, +2.19] | -1.41 [-3.18, +0.38] | -4.16 [-5.97, -2.34] |
| N=1, RVOL ≥1.5 | 139 | +1.11 [-0.04, +2.33] | +0.49 [-0.66, +1.69] | -0.43 [-1.60, +0.76] |
| N=2, RVOL off | 1,019 | +1.32 [-0.91, +3.49] | -3.20 [-5.42, -1.00] | -9.96 [-12.21, -7.72] |
| N=2, RVOL ≥1.0 | 360 | +0.76 [-0.78, +2.26] | -0.83 [-2.38, +0.68] | -3.22 [-4.82, -1.66] |
| N=2, RVOL ≥1.5 | 128 | +0.74 [-0.29, +1.79] | +0.17 [-0.86, +1.20] | -0.68 [-1.73, +0.34] |

QQQ-only N=1 had a 0 bp mean of -0.57 bp/day (95% CI [-1.60, +0.47]) and a
10 bp mean of -6.52 bp/day. The rerun note does not supply its 25 bp result.
The combined basket itself is NVDA-only in the first corpus run because that
corpus had no ETFs; the separate QQQ rerun resolves the missing-symbol issue
but its result summary still does not include annual common-session allocation
or exact exclusion reasons.

## Reusable code and registration state

The daily-capital library keeps 50:50 QQQ/NVDA H1 daily returns, paired same-day
H2 differences, exact decomposition, deterministic 5/10/20-session block
bootstrap, and the independent-day sample-size planner. The planner reports
session counts only; it does not choose or register a future date. The
experiment registry has no HK-7245-ORB entry, so there is no seal, no look
authorization, and no chance of mixing this sample with a later confirmation.

The verdict applies only to this fixed QQQ/NVDA ORB and RVOL family and these
historical inputs. No cell survives the 10 bp gate; the QQQ-only N=1 mean is
negative even at 0 bp. Do not adopt this family or use these explored samples as
confirmation evidence.
