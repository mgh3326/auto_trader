# hk 7300 — US earnings opening gap: first test (pre-registration and status)

Status: **pre-registered (draft, k = 0). The exploration run has not been executed.**
This note fixes the question, the rules and the reporting before any data is read.
It contains no results. The results section is filled in only by a run on the
host that holds the corpus and the event keys (see "Run" below).

Experiment-Manifest-Sha256: 20b703dc1fb5723a76e16fcd7e8fd7369aa90caab2d1b223afd101f5c8ed8407
Experiment-Test-Look: no

Manifest: version 2 (`research/experiments/manifests/hk-7300-us-earnings-gap.json`; version 1 is `363746e2…`, kept in the registry's `previous_manifest_sha256`). Registry id
`HK-7300-us-earnings-gap`). Package: `research/us_earnings_gap/`. Survivorship
label, which every number from the corpus carries: **SURVIVORSHIP_BIASED** (the
universe is active US common stocks at snapshot time; results are biased
optimistic and exploration-only).

## Question

After an earnings release known before the regular open or after the close, does
the opening gap continue to the regular-session close? Does knowing the release
add net return over (A) a price-only gap rule and (C) a price-only rule matched
to B's trade count per year? Regular session only. ORB (hk 7245) is closed and is
not revived here.

## Amendment before any read (manifest version 2)

Mergewake review on PR #2755 raised three points against version 1. All three
were fixed before any corpus or event data was read, so this is a definition
change, not a result-driven one:

1. **Sample-size gate.** The manifest's stopping rule (fewer than 100 B_price_event_sec
   trades means no alpha claim) was not enforced. `run_study` now reports
   `primary_gate.alpha_claim = no_claim` and withholds `tests_primary_theta` below 100.
2. **Coverage gate.** The manifest's 10 percent rule had no denominator. It is now defined
   per provider: release events mapped to a gap window (measured or not) form the
   denominator; events with `session_not_measured` form the numerator; intraday, out-of-range
   and undated events are outside it. Above 10 percent the alpha tests are withheld.
3. **Early closes.** The exit was the last regular bar, which on 13:00 ET early-close days
   could be an extended-hours bar. The regular session now ends at the XNYS close from
   `exchange_calendars` (16:00 ET, or 13:00 ET on early-close days).

`constants.py` is pinned by the version-2 `evaluation_contract_sha256`.

Follow-up corrections in the same review round, with no change to the registered values:

- A measured session also requires the previous session's 09:30 print, as the README and
  module docstrings already define. The code checked only its close.
- The Holm adjustment uses the declared family size (every test, including unavailable
  ones), not only the tests that produced a p-value.
- SEC-to-Benzinga matching is one-to-one per symbol, so a shared accession no longer
  blocks a second symbol.
- The provider lead is a lower bound on Benzinga's lead (first-seen is at or after the
  knowledge time), not an upper bound.
- The report records the effective window (after clipping to the exploration start) and
  the requested window.

## What was decided before reading data

| Decision | Value | Why |
|---|---|---|
| Exploration window | 2016-01-01..2024-12-31 | the corpus's own exploration partition |
| Holdout | 2025-01-01..2026-07-31, sealed, never read | `loader.load_holdout` raises; the reader clips and refuses past it |
| Gap session | first regular session whose 09:30 ET open is after the release is known, with the release known in the window after the previous close | an opening-gap rule needs the gap to be observable at the open |
| Intraday releases | excluded and counted (`intraday_release`) | they are not opening gaps |
| Entry / exit | 09:30 ET bar open / last regular bar close | fixed, observed prints; no touch fills |
| Threshold | `\|gap\| >= 3%` (primary); 2% and 5% sensitivities | fixed before reading; counted in the tuning budget |
| Costs | 0, 10, 25 bp round trip; primary 10 bp | the brief's cost levels |
| Benzinga release time | clock time read as America/New_York; `bmo` = 07:00 ET; `amc` = 16:05 ET; `dmh` excluded | see the finding below |
| SEC release time | `acceptanceDateTime` (UTC) for 8-K item 2.02 | the only real timestamp in the study |
| Primary event source | SEC 8-K item 2.02 | precise and independently timestamped; Benzinga is the secondary rule |
| Tests | one-sided vs cash, two-sided B minus C; Holm over 21 tests | multiplicity over policies and costs |
| Family | 5 policies x 3 costs versus cash, plus 2 pairs x 3 costs | declared in the manifest |

## Finding from the live Benzinga payload

The brief assumes Benzinga gives `bmo`/`amc`/`dmh`. The repository's recorded
earnings fixture (`tests/fixtures/benzinga_calendars/earnings.json`, Apple
2026-10-29) shows a **clock time** (`"time": "16:00:00"`), with no
`bmo`/`amc`/`dmh` code. The rule therefore reads a clock time directly as ET and
keeps the codes as a fallback. The provider table compares this reading with SEC
acceptance times, which is the check on the timezone assumption (time-class
agreement on matched pairs). Until that table exists, the timezone assumption is
`[unverified]`.

## Data and inputs

- Corpus: `us-intraday-corpus-v1` (Alpaca SIP, top 500, 1-minute). It is on a
  research host, not on the machine where this study was built. The reader was
  tested only against synthetic parquet with the corpus column names
  (`symbol`, `ts_utc`, `session_date`, `open`, `close`) in a `dataset/freq=1m`
  hive layout. The real partition layout is confirmed by the first run.
- Benzinga earnings: `BENZINGA_API_KEY`, through the repository's existing
  calendar client. **Not fetched:** the key is not set on the build host, so the
  fetch command was written and not run.
- SEC EDGAR 8-K item 2.02: stdlib fetch from `data.sec.gov` with a declared
  `SEC_EDGAR_USER_AGENT`, no redirects, about 6–7 requests per second. **Not
  fetched:** no declared User-Agent and no universe file on the build host.
- Input hashes and the code SHA are recorded in every run report. This note cannot
  record them yet, because no run has been made.

## Engine checks (synthetic fixtures; no real data)

`tests/research/us_earnings_gap/` has 55 tests against synthetic fixtures; with
the registry lint test (`tests/ci/test_experiment_registry_lint.py`) the combined
run is 119 passed. They cover the gap and return definitions, the
release-to-session mapping (premarket, after close, weekend, intraday,
out-of-range, last-session intraday), the Benzinga and SEC parsers, the one-to-one
match, the policy counts for a fixed universe, Holm, the corpus reader's
timezone and holdout refusals, and the import boundary. Ruff passes on the
package and its tests. The manifest is pinned to `constants.py` by hash, and the
registry lint passes.

## Run (for the host with the corpus and the keys)

```bash
export BENZINGA_API_KEY=...            # on that host only; never printed
export SEC_EDGAR_USER_AGENT="<declared contact>"
ART=~/work/herdr-artifacts/hk-7300-us-earnings-gap
uv run python -m research.us_earnings_gap fetch-benzinga --out $ART/benzinga_earnings.json
uv run python -m research.us_earnings_gap fetch-sec --symbols-file $ART/universe.txt --out $ART/sec_8k_2_02.json
uv run python -m research.us_earnings_gap run --corpus-root <corpus artifact root> \
  --symbols-file $ART/universe.txt --benzinga $ART/benzinga_earnings.json --sec $ART/sec_8k_2_02.json \
  --out $ART/report-exploration.json --acknowledge-survivorship-bias
```

The run writes the alpha table and the provider table as separate blocks, with
input hashes, the code SHA and the host.

## Results

Not produced. The exploration run has not been executed (see Status). When it
runs, this section will hold:

1. **Alpha (exploration window, survivorship-labelled):** trades, mean net
   return per trade at 0/10/25 bp, hit rate, gap-held rate and per-year means
   for A, B (SEC), B (Benzinga) and both C matches; the primary tests with raw and
   Holm-adjusted p-values.
2. **Provider table (separate):** Benzinga and SEC event counts; matched pairs and
   one-sided unmatched counts; exact event-date agreement; time-class agreement and
   its crosstab (this is the timezone check); Benzinga first-seen lead as an
   lower bound; Benzinga revision share; and, for each provider, how many events
   mapped to a measured gap session and why the rest did not.

Until the run is made, the honest answer to the hypothesis is "not tested".

## Reading rules for the eventual results

- Do not read the holdout. A 2025+ read is a registered test look and must
  increment `k`.
- A result on fewer than 100 B (SEC) trades is `insufficient`, and makes no alpha
  claim. More than 10 percent unmeasured events is a coverage failure, and makes
  no alpha claim.
- Survivorship bias is optimistic. A positive result is an upper bound on the
  real effect, not evidence of it.
- The provider table never bears on alpha, and alpha never bears on which
  provider is faster.
