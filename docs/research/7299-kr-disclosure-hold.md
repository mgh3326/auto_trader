# KR disclosure-HOLD (hk 7299; daily-bar manifest v2 hk 7355)

## Current version: v2 on daily bars (hk 7374)

Status: manifest v9 pre-registered, draft, k = 0. No test look has been taken.
The registry's current manifest is v9 (`research/experiments/manifests/h-7299-kr-disclosure-hold-v2.json`
— the file name keeps v2 — hash `aca045f232db2ea2099b7a1c440376f7f9be8567261e60d07c43bb17b2402903`,
`version` 9). `previous_manifest_sha256` holds the v1 to v8 hashes. Pre-registration:
`research/kr_disclosure-hold/PREREG_V2.md` (sha256 `1f6301dfa64dea3a6e18f43445e9601b99f4dadd2713764fd560b28c0cc6cffd`).

Version 4 answered review round 2 before any read: the design output has counts only (no returns,
arm metrics or verdict); an exit not yet loaded is purged, not dropped; the test look needs an
`--as-of` after the last exit has settled, one reservation per manifest hash in an append-only ledger
outside the repository, and both code and contract pins filled and matching this code. Version 5 adds
the prior-exposure resolution (`hashes.exposure_resolution`, status `resolved`, a decision reference and a statement),
validated before the reservation. Version 6 restricts the sealed read to the exact
test window (lookback included) and pins the look ledger path in the manifest (`hashes.look_ledger`).
Version 7 introduced NULL-symbol KR dilution receipt resolution at read time with the shared hk 4591 exact-name
resolver. It records `stored` or `inferred_name_registry` per receipt and counts unresolved receipts
by the resolver's closed reasons. Only `corp_cls` `유` and `코` enter the v2 receipt set. The registry
is fetched by the API container using its existing OpenDART configuration. Version 8 also accepts
OpenDART official-list classes `Y`/`K`, verifies an inferred registry row against the filing's
`corp_code`, and makes unresolved receipt dates incomplete for hold coverage. A judged run requires
one available registry snapshot before it reserves the look; the snapshot digest is included with
the input hashes. Version 9 specifies fail-closed coverage: any eligible unresolved disclosure
makes its event date incomplete for every symbol, even with a succeeded partition, so no candidate
can be labeled `no_disclosure` across an issuer-identity gap. No test look was taken; `k` remains 0.

Version 3 answers review findings on PR 2764 before any read: the design run's reads are capped
at 2026-06-30 and decisions whose exit reaches 2026-07-01 are purged; and the public filing instant
is the availability floor, because `first_received_at` is NULL for historical DART rows (migration
`20261125_hk6513` added it without backfill; the DART writer fills it from hk 6968).

Why v2: the v1 design window read 0 minute bars and 0 receipts (`research.kr_candles_1m`
starts 2026-11-24). v2 keeps the question and the two legs and re-expresses them on
`public.kr_candles_1d` (from 2025-05-09) and DART dilution rows in `market_events`
(from 2026-01-19). Decision at the KRX open of D on data closed by D-1; entry at the D open,
exit at the close of D (h = 0) or D+4 (h = 4); costs 0, 20 and 40 bp; verdict at 40 bp.
Hold rule: a dilution disclosure in the 5 sessions before D, known before the open. Coverage:
a decision is covered only where every hold-window session has a succeeded DART partition and
no eligible dilution receipt with an unresolved symbol.

| File | Role |
|---|---|
| `v2_spec.py` | every fixed v2 constant, mirrored by `PREREG_V2.md` (tests assert the literals) |
| `v2_engine.py` | pure: candidates from D-1, hold states, fills, the three arms, metrics, verdict |
| `v2_data.py` | the only v2 database code: one read-only transaction, daily bars, and KR receipts with read-time symbol resolution |
| `v2_run.py` | CLI: manifest and registry agree, the pre-registration pin matches the file, test window needs a registered look, `--out` is absolute, outside the repository and write-once |

Tests: `tests/research/kr_disclosure_hold/test_v2_engine.py` and `test_v2_guards.py` (synthetic only).
v1 registry-dependent tests were updated: v1 is superseded before any test look, so `run.py`
refuses with `superseded` and points at `v2_run`. The v1 pure functions are unchanged.

### Commands (v2)

Dry check, no database read:

```bash
docker exec <api-container> python -m research.kr_disclosure_hold.v2_run --dry-run --window design
```

Mechanics and coverage on the design window (no verdict):

```bash
docker exec -e AT_CODE_SHA=<commit sha> <api-container> \
  python -m research.kr_disclosure_hold.v2_run --window design \
  --out /tmp/kr-disclosure-hold-v2/design-<UTC date>.json
```

The test window `2026-07-01..2026-11-27` is refused unless the registry holds a test look for the
current v9 manifest hash, both pins are filled and equal to this code, `--as-of` is after the last exit has
settled, and a reservation is written to `--look-ledger`. Before the first test look, in one commit:

1. Fill the pins in the manifest: `code_files_sha256` (print it with
   `python -c "from research.kr_disclosure_hold.v2_run import code_files_sha256 as f; print(f())"`)
   and `evaluation_contract_sha256` (the same with `evaluation_contract_sha256`). Fill `dataset_inputs_sha256`
   from the first run's output. That is a manifest change: `version` 10, the v9 hash moved to
   `previous_manifest_sha256`, the new hash set in the registry.
2. Append `{seq, at, manifest_sha256, report, report_sha256}` to `test_looks` and set `k` to 1.
3. Run `python3 scripts/ci/experiment_registry_lint.py`.

Then the first test look. `--as-of` is the KST day after the last exit has settled; the command refuses
earlier dates and prints the earliest one. The ledger is an append-only file outside the repository; a
second test reservation for this manifest hash is refused, and a reservation is kept even if the run fails.

```bash
docker exec -e AT_CODE_SHA=<commit sha> <api-container> \
  python -m research.kr_disclosure_hold.v2_run --window test --as-of <YYYY-MM-DD> \
  --look-ledger /var/lib/at-research/kr-disclosure-hold-v2/look-ledger.jsonl \
  --out /tmp/kr-disclosure-hold-v2/test-<UTC date>.json
```

The authority for one look per manifest is `research/experiments/registry.json` `test_looks` (with `k` counted in the same commit), checked by `scripts/ci/experiment_registry_lint.py` against the base branch; the `--look-ledger` file is only a same-host convenience check and does not enforce a single look across hosts or containers.

The look commit fills `hashes.look_ledger` with the same persistent path, which must be a volume shared by the run host and not `/tmp`.

The design output reports counts only (`judged: false`, no returns, no verdict). Only the exact registered test window is judged and reserves the look. A partial slice that
overlaps `2026-07-01..2026-11-27` is refused before any read, dry runs included.

### Design-window symbol-resolution and coverage

The Pi read-only v8 run at head `43d82b02e` produced output SHA-256
`7a232498b715b0ba08767d9402eef4cfd99e510213c0ac74cc372e0105865bdf`. It read 215,712 daily
bars, 1,653 receipt rows, and 163 partition rows. All 1,646 eligible dilution receipts had NULL
stored symbols.

| Basis / unresolved reason | Count in v8 design run |
|---|---:|
| Eligible KR receipts | 1,646 |
| Resolved: `stored` | 0 |
| Resolved: `inferred_name_registry` | 1,581 |
| Unresolved: `no_registry_match` | 35 |
| Unresolved: `unlisted` | 25 |
| Unresolved: `ambiguous_corp_name` | 5 |
| Unresolved: `registry_unavailable` | 0 |

**Why 89 of 110 decision days are not covered.** This is the v9 fail-closed identity rule, not a
partition failure or a `first_received_at` requirement. `assemble_v2` removes every event date
with at least one eligible unresolved issuer from `collected_days`; any decision whose five-session
hold window includes that date is `not_collected`, even if the DART partition succeeded. An
unresolved filing could belong to any candidate, so treating it as no disclosure could create a
false negative. The rule is intentional; the coverage cost is substantial and is part of the
design result. `receipts_in_window` counts only receipts for candidates that pass coverage, so its
value of 1 is not a count of all receipt rows.

| Coverage diagnostic | v7 run at `31a2ecabc` | v8 run at `43d82b02e` |
|---|---:|---:|
| Not-covered decision days | 10 / 110 | 89 / 110 |
| `receipts_in_window` | 31 | 1 |
| Purged decisions | 46 | 0 |
| Breakout: covered / `not_collected` candidates | 599 / not reported | 107 / 545 |
| Breakout: filled (reported) / skipped | 592 (h0), 585 (h4) / 9 | 100 / 0 |
| Pullback: covered / `not_collected` candidates | 748 / not reported | 149 / 713 |
| Pullback: filled (reported) / skipped | 735 (h0), 723 (h4) / 17 | 136 / 1 |
| Receipts in decision window / with `first_received_at` | 31 / 0 | 1 / 0 |

Before that look, settle the open exposure point in `PREREG_V2.md` (the 2026-10-01..11-27 part of the
test window: whether other hypotheses read it). The report carries the two lint markers, the manifest hash
and the test-look marker, and is frozen.

### Known limits (v3)

- **Prior exposure.** ROB-1054 and ROB-1055 read 2026-01-02..2026-09-30 for other hypotheses. The
  design window and 2026-07-01..2026-09-30 of the test window carry that exposure. Not hidden; the
  manifest `exposure_audit` says so.
- **Availability floor.** `first_received_at` is NULL for historical DART rows, so a hold is decided by
  the public filing instant (receipt time, or the end of the event date). Late ingestion is only
  visible for rows that carry our ingest time; `receipts_with_first_received` in the diagnostics shows
  how many do.
- **Purge, not read.** Decisions whose exit reaches 2026-07-01 are purged. The design run reads no row
  on or after that date.
- **Classification by report name.** Dilution kinds are matched by report-name prefix, as in v1. The
  structured hk 6582 fields were not checked for these rows; the brief's "structured field where present"
  path is not used.
- **Read-time symbol resolution.** Name lookup is exact after whitespace normalization against the
  current OpenDART corpCode registry. An issuer name change after the event can miss; that receipt is
  counted as `no_registry_match`. No fuzzy matching or corp-code-as-symbol fallback is used.
- **Daily fills are a bracket, not a fill model.** Entry at the D open, exit at a close. No slippage model.
  The verdict is at 40 bp only.
- **Overlapping holdings.** Horizon 4 trades are grouped by entry session in the equity curve.
- **Pullback leg is a proxy** (top-20 by value with return at or below the universe median).

## v1 (intraday bars, superseded by v2 before any test look)

Status: superseded. The v1 manifest (hash `296181131d6aef6173cf4c250ce125d1bc79315252be16d452abd921c2f42ee8`)
is kept in `previous_manifest_sha256`. The v1 run guard refuses with `superseded`.

Status (historical): engine built and pre-registered, k = 0. No test window has been read.
Pre-registration: `research/kr_disclosure_hold/PREREG.md` (sha256
`fcf73aeac6bfa5759b92357a0f2f8f614d441e3cbf6ede66d21136ba856e47e5`).
Manifest: `research/experiments/manifests/h-7299-kr-disclosure-hold.json`
(registry manifest hash `296181131d6aef6173cf4c250ce125d1bc79315252be16d452abd921c2f42ee8`).

## Question

For a KR buy candidate that the price rule already selected, does holding the
entry when a dilution disclosure was received before 09:15 KST beat entering it
anyway (A), and beat a price-only filter with the same entry count (C)? Two legs:
the breakout candidates and a pullback control population.

## What is in the package

| File | Role |
|---|---|
| `spec.py` | every fixed constant, mirrored by the pre-registration (tests assert the literals) |
| `events.py` | dilution kind by report name, receipt time, hold state with precedence (pure) |
| `market.py` | 09:00–09:14 candidate features, breakout and pullback legs, conservative fills (pure) |
| `arms.py` | A / B / C arms, metrics, daily equity and drawdown, the pre-registered verdict (pure) |
| `data.py` | the only database code: one `REPEATABLE READ, READ ONLY` transaction, statement timeout, a SELECT-only guard, a row digest per input |
| `run.py` | CLI with three guards: manifest hash equals the registry, the test window needs a registered look, `--out` is absolute, outside the repository and write-once |

Tests: `tests/research/kr_disclosure_hold/` (50 tests on synthetic rows; no
database, no network). Ruff is clean. The Dockerfile contract tests pin the
image surface (see below).

## Image surface

`Dockerfile.api` ships the v1 and v2 package files, `PREREG_V2.md` (the v2 run checks its hash at run time),
`research/experiments/registry.json` and the v2 manifest (no v1 manifest, no caches; the v1 guard refuses
before it would read it). `tests/scripts/test_dockerfile_api_ships_nautilus_scalping.py` pins these files
explicitly, the same way it pins the other research closures.

## Commands

Dry check, no database read (use the design window first):

```bash
docker exec <api-container> python -m research.kr_disclosure_hold.run --dry-run --window design
```

Mechanics and sample planning on the design window (no verdict; read-only):

```bash
docker exec -e AT_CODE_SHA=<commit sha> <api-container> \
  python -m research.kr_disclosure_hold.run --window design \
  --out /tmp/kr-disclosure-hold/design-<UTC date>.json
```

The test window `2026-10-01..2026-11-27` is refused unless the registry holds a
look for the current manifest hash. The look is the first step of the first
test run, in one commit:

1. Fill the pending pins (`code_sha`, `dataset_inputs_sha256`, `evaluation_contract_sha256`)
   in the manifest, which is a manifest change: `version` 2, the old hash moved to
   `previous_manifest_sha256`, the new hash set in the registry.
2. Append `{seq, at, manifest_sha256, report, report_sha256}` to `test_looks` and
   set `k` to 1 (the report file itself is written after the run and cites the hash).
3. Run the lint (`python3 scripts/ci/experiment_registry_lint.py`).

Then the first test look:

```bash
docker exec -e AT_CODE_SHA=<commit sha> <api-container> \
  python -m research.kr_disclosure_hold.run --window test \
  --out /tmp/kr-disclosure-hold/test-<UTC date>.json
```

The run output names each leg's verdict and writes the JSON with the row
counts, the sha256 of every input read, the code SHA, the host and the manifest hash.
Then write the report under `research/experiments/reports/` with the two lint markers (the manifest
hash and the test-look marker), and freeze it.

## Known limits, to settle before the look

- **Receipt-time coverage.** hk 7122 records DART receipt times that are still
  pending for 2026-11-25..27 (0 of 2098 applied). Most dilution rows may carry date
  precision only. Those give `unknown_time` on the decision day and count against
  the 20 % unknown-share limit. A low-coverage design window is expected to read
  INSUFFICIENT, which is an allowed outcome.
- **Spent windows.** ROB-1054 and ROB-1055 read 2026-01..09 for other hypotheses.
  The design window is for mechanics only and carries no verdict here.
- **Minute-bar completeness.** `research.kr_candles_1m` coverage per symbol and
  session is not checked yet. A candidate with an incomplete opening window is
  counted as `incomplete_opening_window`, not dropped silently. Check the count
  in the design run before reading any verdict.
- **Pullback leg is a proxy.** The pre-registered control is the top-20 traded
  value names with relative return at or below zero, not the full ROB-6039 undervalued
  leg. The verdict on that leg speaks only to that proxy.
- **Fills are one-sided.** Entry at the high and exit at the low are the
  conservative bracket. They are not a fill model. Sensitivity to a touch model is
  not in this round.
- **No venue fills from combined bars.** Only KRX venue bars are read.
- **Dilution types.** Rights issues, convertible bonds and bonds with warrants are
  judged together per leg, with per-kind counts reported. No other disclosure type
  is in scope.

## Not in scope

Orders, the buy gate, scheduler registration, production table writes, US or crypto,
NXT and after-hours venues.
