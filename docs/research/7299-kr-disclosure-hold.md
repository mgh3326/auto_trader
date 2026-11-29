# KR disclosure-HOLD first round (hk 7299)

Status: engine built and pre-registered, k = 0. No test window has been read.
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

`Dockerfile.api` now ships exactly the seven package files, `research/experiments/registry.json`
and the manifest (no `PREREG.md`, no caches). `tests/scripts/test_dockerfile_api_ships_nautilus_scalping.py`
pins these files explicitly, the same way it pins the other research closures.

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
