# US earnings opening gap — first test (hk 7300)

Pre-registered: `research/experiments/manifests/hk-7300-us-earnings-gap.json`
(registry id `HK-7300-us-earnings-gap`, k = 0). The numbers in the manifest and
`constants.py` are fixed; a test fails if they drift apart. Results and
interpretation live in `docs/research/hk-7300-us-earnings-gap.md`.

Research only. No broker, order, ledger, database, scheduler or policy path is
imported (`tests/research/us_earnings_gap/test_guards_cli.py` checks the import
boundary in a fresh interpreter). Nothing is written into the repository: raw
events and reports go under an artifact directory outside git.

## Question

After an earnings release that is known before the regular open or after the
close, does the opening gap continue through the first regular-session window,
and does knowing the release add net return over a price-only gap rule and over
a price-only rule matched to the same trade count per year? Regular session
only. Holdout 2025-01-01..2026-07-31 is sealed and never read.

## Frozen rules (see `constants.py`)

| Item | Rule |
|---|---|
| Gap session | The regular session S whose 09:30 ET open is the first after the release is known, with the release known in `[close of the previous calendar session, 09:30 ET of S)`. A release during regular hours is `intraday_release` and is not an opening-gap event. |
| Entry | Open of the 09:30 ET bar of S. |
| Exit | Close of the last regular bar of S. The regular session ends at the XNYS close from `exchange_calendars`: 16:00 ET, or 13:00 ET on early-close days. Bars at or after the session end are never the exit. |
| Gap | `entry / prior session exit close - 1`. Price-only threshold `\|gap\| >= 3%`. Sensitivities 2% and 5% are reported and counted. |
| Trade | Sign-adjusted open-to-close return (`side * (exit/entry - 1)`, side = sign of the gap). Equal capital per trade. |
| Costs | 0, 10 and 25 bp round trip, deducted once per trade. Primary: 10 bp. |
| A | Every measured session with `\|gap\| >= theta`. |
| B | A restricted to sessions with a usable release mapped to them. Two providers: SEC 8-K item 2.02 (primary, real acceptance timestamp) and Benzinga (secondary). |
| C | Price-only, matched count: per calendar year, the same number of sessions as B, chosen by largest `\|gap\|`. |
| Tests | Mean net return versus cash (one-sided normal approximation), and B minus C (two-sided Welch), Holm-adjusted over 21 tests. Reported only when the primary gate passes: at least 100 B_price_event_sec trades and no provider's unmeasured share above 10 percent (see `primary_gate` in the report). |
| Measured | A symbol-session needs a 09:30 bar, an exit bar at the day's close (within 5 minutes), and the same for the prior session. Otherwise it is absent, not zero. |

Release times. Benzinga's live earnings rows carry a clock time (for example
`"16:00:00"`, Apple's after-close release), not the `bmo`/`amc`/`dmh` codes the
original brief assumed. The clock is read as America/New_York. The codes are
accepted too: `bmo` = 07:00 ET, `amc` = 16:05 ET, `dmh` is excluded. The
provider table checks the Eastern assumption against SEC acceptance times
(time-class agreement). SEC `acceptanceDateTime` is ISO-8601 UTC.

## Layout

| File | Role |
|---|---|
| `constants.py` | Every pre-registered value; pinned to the manifest by a test |
| `sessions.py` | Calendar, measured symbol-sessions, release-to-session mapping (pure) |
| `events.py` | Benzinga and SEC rows to one event shape; closed exclusion reasons (pure) |
| `stats.py` | Policies A, B, C; net returns; tests; Holm (pure) |
| `providers.py` | Provider speed and coverage table, kept separate from alpha (pure) |
| `study.py` | One pure function from aggregates and events to the report |
| `corpus.py` | Streaming pyarrow reader of the 1-minute corpus, through the same survivorship and holdout gates as `research/us_intraday_corpus/loader.py` |
| `fetch.py` | Benzinga fetch (existing client, key from `BENZINGA_API_KEY`) and SEC fetch (stdlib, `SEC_EDGAR_USER_AGENT`, no redirects) |
| `cli.py` | `fetch-benzinga`, `fetch-sec`, `check-inputs`, `run` |

## Commands

Set the environment only on the host that holds the data. Nothing here is
scheduled.

```bash
# 1. Event history (needs a Benzinga key and a declared SEC User-Agent).
export BENZINGA_API_KEY=...            # never commit or print it
export SEC_EDGAR_USER_AGENT="<name> <email>"   # the operator's declared contact
ART=~/work/herdr-artifacts/hk-7300-us-earnings-gap
uv run python -m research.us_earnings_gap fetch-benzinga --out $ART/benzinga_earnings.json
uv run python -m research.us_earnings_gap fetch-sec --symbols-file $ART/universe.txt --out $ART/sec_8k_2_02.json

# 2. Hash the inputs before reading the corpus.
uv run python -m research.us_earnings_gap check-inputs --symbols-file $ART/universe.txt \
  --benzinga $ART/benzinga_earnings.json --sec $ART/sec_8k_2_02.json

# 3. The exploration run (2016-01-01..2024-12-31). The flag confirms the
#    survivorship-biased label has been read; without it the run refuses.
uv run python -m research.us_earnings_gap run \
  --corpus-root ~/work/herdr-artifacts/us-intraday-corpus-v1 \
  --symbols-file $ART/universe.txt \
  --benzinga $ART/benzinga_earnings.json --sec $ART/sec_8k_2_02.json \
  --out $ART/report-exploration.json --acknowledge-survivorship-bias
```

`universe.txt` is the corpus's top-500 symbol list (one ticker per line; `#`
comments allowed). The corpus path is the artifact root that contains
`dataset/freq=1m`.

## What a report contains

`run` writes one JSON with the label, the window, the corpus id, the code SHA
(`git rev-parse HEAD`), the host, the read statistics (`symbols_without_rows`
is listed), the input file hashes, and two separate blocks: `alpha` (calendar,
measured sessions, policies at each theta, primary tests with Holm) and
`providers` (coverage, one-to-one matching, time-class agreement, Benzinga
first-seen lead as a lower bound, revisions, and why events did or did not map
to a gap session).

## Known limits

- The corpus is survivorship-biased (active symbols only) and has documented
  caveats (`PAGE_COMPLETENESS = UNVERIFIED`, PSKY with no exploration rows, and
  point-in-time ticker identity). Every number carries the label.
- Benzinga first-seen is our first snapshot, not the provider's publication
  time, so the lead it implies is a lower bound.
- SEC item 2.02 covers filings only where the company files an 8-K, so small
  issuers may be missing; the coverage table shows the gap instead of hiding it.
- Normal-approximation p-values on a few hundred trades are approximate.
- Extended hours, ATS, and dmh/undated releases are out of scope or excluded
  and counted, not observed.
