# KR disclosure-HOLD v2 on daily bars — pre-registration (hk 7355)

Status: draft, k = 0. Hypothesis `H-7299-kr-disclosure-hold`; manifest file
`research/experiments/manifests/h-7299-kr-disclosure-hold-v2.json`, version 6. Manifest v1
(`h-7299-kr-disclosure-hold.json`, intraday 09:00–09:15 bars), manifest v2 (the first daily
version), manifest v3, manifest v4 and manifest v5 are superseded before any test look was made; their
hashes are kept in `previous_manifest_sha256`. No window has been read under this version. v1
(`PREREG.md`) stays as written.

**Change from v5 (review round 5, before any read).** Only the registered test window may read the
sealed period, lookback included: a window whose data read (60 calendar days before its start, to its
read end) touches 2026-07-01..2026-11-27 must be exactly that window. The one look ledger is the path
pinned in the manifest (`hashes.look_ledger`); any other `--look-ledger` path is refused, so the look
cannot be reserved twice under another path.

**Change from v4 (review round 4, before any read).** The test look also requires the prior-exposure
question for 2026-10-01..2026-11-27 to be resolved in the manifest (`hashes.exposure_resolution`:
status `resolved`, a `decision_ref` and a `statement`), validated before the reservation. The
one-look ledger is locked while it is read, checked and appended, and a corrupt line is a named
refusal. The exit search is bounded. The design output and the rest of the procedure are unchanged.

**Change from v2 (review findings on PR 2764, before any read).** (1) The v2 design run read
bars and partitions up to 20 calendar days past its window end, which reached the sealed test
period for late-June decisions. v3 caps every read of a window that ends before 2026-07-01 at
2026-06-30, and purges decisions whose exit would fall on or after 2026-07-01. (2) The
`first_received_at` column is NULL for every DART row ingested before the writer filled it
(migration `20261125_hk6513` added the column without backfill; the DART writer fills it from
hk 6968). v2 therefore classified every candidate `unknown_time`, so none could be held and every
verdict was INSUFFICIENT by construction. v3 takes the public filing instant as the availability
floor for every row (see Availability).

## Why v2

The v1 design window read 0 minute bars and 0 receipts: `research.kr_candles_1m`
starts 2026-11-24. The daily table `public.kr_candles_1d` covers 2025-05-09 on, and
DART dilution rows in `market_events` cover 2026-01-19 on (3,660 titles among the three
dilution kinds). v2 keeps the same question and the same two legs, and re-expresses
them on daily bars that exist for the window.

## Question

For a KR buy candidate that a daily-bar rule has already selected, does holding the
entry (skipping it) when an official dilution disclosure was known before the KRX open
improve net return versus entering it anyway, and versus a price-only filter that
removes the same number of entries? Two legs are judged separately: the breakout leg
and the pullback control.

This round does not place orders, change the buy gate, or write to any production
table.

## Data and points in time

- Bars: `public.kr_candles_1d`, venue `KRX` only. The session date of a bar is its
  `time` read in Asia/Seoul. A bar is **complete** when its volume and value are
  positive and its open, close are positive. Only complete bars rank, fill or define the
  universe.
- Dilution disclosure: a `market_events` row with `source = 'dart'`,
  `category = 'disclosure'`, `market = 'kr'`, whose report name (whitespace and `[...]`
  tags removed, `주요사항보고서(` stripped first) starts with `유상증자결정` (rights
  issue), `전환사채권발행결정` (convertible bond) or `신주인수권부사채권발행결정` (bond
  with warrant). Classification is by report name only, as in v1. Structured hk 6582
  fields are not consulted: the classification is an exact title match, which is the
  fallback the brief allows when no structured kind field exists for these rows.
- Receipt: `published_at` when its precision is `minute` or `second`; otherwise the
  `HH:MM` in `raw_payload_json.rcept_dt` read as KST on `event_date`; otherwise date
  precision only.
- Availability of one disclosure (the time it could be known to a trader):
  `max(filing instant, first_received_at)` when our ingest time is known, otherwise the filing
  instant alone. The filing instant is the receipt time (`published_at` at minute or second
  precision, or the `HH:MM` in `raw_payload_json.rcept_dt` read as KST on `event_date`) when
  known; otherwise the end of `event_date` (KST). A filing dated on or before D-1 is public
  before the KRX open of D, so this floor needs no ingest time.
- Coverage of `first_received_at`, stated: it is NULL for every row ingested before the DART
  writer filled it (hk 6968). Our ingest time only moves availability later; a row without it is
  held by its filing instant. The run reports how many hold-window receipts carry it
  (`receipts_with_first_received`). A late-ingest state is therefore only possible for rows that
  carry it.

## Decision and candidate generator (fixed; no parameter is tuned)

The decision for session D is taken at the KRX regular open of D (09:00 KST) using only
data closed by the session before D (D-1). Let `prev` be the session before D and
`U` the complete KRX bars of `prev`.

- `ret` = close(prev) / open(prev) − 1 for each symbol of `U`; `med` = median of `ret`
  over `U`.
- `value` = traded value of `prev` (KRW). Ranking: the `TOP_N = 20` symbols of `U` with the
  largest `value` (ties: symbol ascending).
- **Breakout leg**: top-N, and close(prev) strictly above the maximum close of the 20
  sessions before `prev` (`BREAKOUT_LOOKBACK_SESSIONS = 20`). A top-N symbol with a
  missing lookback close is counted as `incomplete_history` and excluded, not guessed.
- **Pullback control leg** (v1's control re-expressed on daily bars): top-N with
  `ret − med <= 0`.

A session D with no complete bar for `prev` is counted as `days_without_universe` and
yields no candidate.

## Fills (conservative bracket, as stated; no fill model is fitted)

- Entry: the open of D, fill price = the open of the complete KRX bar of D. No complete
  bar means `no_entry_bar` (not zero, not filled).
- Exit: the close of the session `D + h`, with `h` in `HORIZONS_SESSIONS = (0, 4)` XKRX
  sessions after D; `h = 0` is the close of D itself. No complete bar means `no_exit_bar`.
  (The manifest counts the sessions a position spans, D inclusive, as `horizon_sessions`
  = 1 for h = 0 and 5 for h = 4; the purge and gap rules use that count.)
- Gross return = exit close / entry open − 1. Net return = gross − round-trip cost.
- Entry slippage = entry open / close(prev) − 1 (the decision reference is the close of
  the session before D).

## Costs

Round-trip cost in fraction of notional, reported at three levels: 0, 20 and 40 bp.
**The verdict is judged at 40 bp only** (`PRIMARY_COST = 0.004`, the ROB-1054/1055 cost
table). 0 and 20 bp are sensitivity reports, not part of the verdict.

## Hold rule and hold states

Hold window: the `HOLD_SESSIONS = 5` XKRX sessions immediately before D (D-5 to D-1). The
decision session itself is excluded. A dilution disclosure whose `event_date` is in that
window is considered.

Per disclosure, against the decision instant `open(D)` (09:00 KST of D): `held` when its
availability is before `open(D)`, otherwise `late_ingest` (first available after the open).
Per candidate, precedence: `held > late_ingest > no_disclosure`. Covered decisions have no
unknown hold state because each symbol-attributed receipt has a provable filing instant on or
before D-1. A dilution receipt whose symbol cannot be resolved is not assigned by guesswork.

**Coverage.** A decision D is covered only if every session of its hold window has a
DART ingestion partition with status `succeeded` (`market_event_ingestion_partitions`,
`source = 'dart'`, `category = 'disclosure'`, `market = 'kr'`) and has no eligible KR dilution
receipt with an unresolved symbol. A session with any unresolved eligible receipt is treated
as incomplete for every symbol: the filing could belong to any candidate, so an unresolved
issuer must not be read as `no_disclosure`. Such a date makes every decision whose five-session
hold window includes it `not_collected`, even when its ingestion partition succeeded. This is
intentionally fail-closed and can reduce coverage substantially. `not_collected` candidates are
counted and excluded from every arm. DART collection starts 2026-01-19; decisions whose window
starts earlier are also `not_collected`.

Only `held` skips an entry.

**Purge.** A decision whose longest exit (D + 4 sessions) reaches the first session of the
sealed test period (2026-07-01) is purged: state `purged_label_window`, no fills, counted, and
excluded from every arm. A design-window run reads no row dated on or after 2026-07-01, so the
purge is exact and the test period is never loaded before the look.

## Arms (identical candidates, times, exits, costs, per leg and horizon)

- **A — price only**: every filled covered candidate of the leg and horizon.
- **B — price + hold**: A minus candidates with state `held`.
- **C — matched price filter**: per calendar year of the evaluated window, remove as many
  A candidates as B removed in that year, lowest `value` first (ties: symbol ascending).
  The count is pre-set by B's yearly removal, not tuned.

## Returns and portfolio view

- Trade return = net return above.
- Daily return of an arm = mean of the net returns of trades **entered** on that session;
  0 on a session with no entry.
- Equity = product of (1 + daily return) over every session of the window; max drawdown =
  largest peak-to-trough decline.
- Approximation, stated: a trade with `h = 4` is realised four sessions later, but the daily
  series groups trades by entry session. Overlapping holdings are not netted.

## Metrics reported per arm, leg, horizon and cost

n trades, entry rate (filled / covered candidates), median net, mean net, share of positive
net, mean of the top 25 % minus the bottom 25 % (by net), max drawdown, mean entry slippage.
For the skipped set (A minus B): losses avoided = −sum of negative net, gains missed = sum of
positive net, n. Counts per hold state and per dilution kind; `not_collected` and
`incomplete_history` counts; fill-state counts.

## Verdict (pre-registered; no other rule)

Per leg and horizon, at 40 bp, comparing B with A and C:

- **INSUFFICIENT** if A has fewer than 30 filled trades or the skipped set has fewer than 10
  trades. (The v2 unknown-share limit is dropped: unresolved-identity dates are excluded as
  `not_collected`, so covered candidates have no unknown hold state.)
- **PASS** if: median net(B) > median net(A), median net(B) > median net(C), mean net(B) >
  mean net(C), and the sum of net over the skipped set is negative.
- **FAIL** otherwise.

There are four verdicts (two legs × two horizons). A PASS on one horizon does not imply the
other. The report does not generalise to other markets, other dilution types, NXT or
after-hours venues, or the live buy gate.

## Windows and sealing

- Design window `2026-01-19..2026-06-30`: read only for mechanics, coverage and sample
  planning. Not judged. Its first session is the first DART collection day. Its reads stop at
  2026-06-30 (no row on or after 2026-07-01 is loaded); decisions whose exits would reach
  2026-07-01 are purged.
- Test window `2026-07-01..2026-11-27`: the first look on this manifest version. The run
  refuses it unless the registry holds a test look for this manifest hash.
- Prior exposure (stated, not hidden): the v1 manifest records that ROB-1054 and ROB-1055
  read 2026-01-02..2026-09-30 for other hypotheses. The design window and the part of the
  test window before 2026-10-01 (2026-07-01..2026-09-30) therefore carry prior exposure to
  other hypotheses' reads. This hypothesis has no verdict in the design window. Whether other
  hypotheses read 2026-10-01..2026-11-27 is not recorded in the repository; this is an open
  point for the operator before the test look.
- `k` = 0. Every test look appends a `test_looks` entry and increments `k`.

## Frozen code and data pins

- Code: `research/kr_disclosure_hold/` (`v2_spec.py`, `v2_engine.py`, `v2_data.py`,
  `v2_run.py`; v1 files unchanged). The first test look pins the code SHA in the manifest
  (`code_sha` pending).
- Inputs: every run records the sha256 of the canonical rows it read (`daily_bars`,
  `receipts`, `partitions`), the git commit SHA and the host name. Outputs go outside the
  repository, write-once.

## Test look: maturity, one look, pins (manifest v4)

- **Design output has no verdict.** A run that is not the registered test look reports
  mechanics and counts: candidates, fill states, hold states, purged and not-collected counts,
  the skipped count. It reports no returns, no arm metrics and no verdict (`judged` is false).
- **Maturity cutoff.** The test look is run only after the window's last decision has settled:
  `--as-of` must be the day after the exit session of the window's last decision (the session
  four sessions after 2026-11-27). The run reads through `as_of` minus one day. Every exit
  session that is not in the loaded calendar purges its decision (`purged_label_window`), and
  the look is refused before any read if `as_of` is earlier than that cutoff. A test look
  therefore covers the whole registered window, not a smaller population.
- **One look per manifest.** A test look appends a reservation to `--look-ledger`, an
  append-only file outside the repository, before any row is read. The ledger is the single path
  pinned in the manifest (`hashes.look_ledger`, filled at the test-look commit); any other path is
  refused. The read, the check and the
  append run under an exclusive lock on a sidecar file, so concurrent runs cannot both reserve it.
  A second test reservation for the same manifest hash is refused, and a corrupt ledger line is a
  refusal that names the line. A reservation is kept even if the run fails later.
- **Prior exposure resolved.** The test look is refused until the manifest records the resolution of
  the prior-exposure question for 2026-10-01..2026-11-27 (`hashes.exposure_resolution`, with
  status `resolved`, a `decision_ref` and a `statement`). The question is the operator's to settle
  before the look.
- **Pins.** The test look needs two manifest pins filled and equal to the values this code
  computes: `code_files_sha256` (sha256 over the study's module files, names included) and
  `evaluation_contract_sha256` (sha256 of the verdict section above). A commit SHA is not used,
  because a commit cannot contain its own SHA. `dataset_inputs_sha256` is recorded by the run.
  The pins are filled in the look commit, before the look.

## Stopping and scope

- Stop at the first test look. Changing any rule above is a new manifest version (new hash,
  `previous_manifest_sha256`), not a re-run. Version 3 (this text) is the first with a read cap
  and a purge; the v1 and v2 hashes are kept.
- Out of scope: other dilution types, NXT and after-hours venues, US, crypto, orders, the buy
  gate, scheduler registration, production table writes, intraday fills.
