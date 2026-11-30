# hk 7261 — Toss Phase-2 staging review for research use

**Verdict: APPROVED FOR RESEARCH WITH EXCLUSIONS.**

The corpus is structurally sound and internally consistent, its prices agree with
official daily data, and its timing/label contract matches the documented Toss
bar-end contract. One provider defect is real and bounded: **`volume` (and the
derived `value`) is not share volume for most symbol-days before 2022-11-23**, and
must be excluded there. Every other caveat is either a documented staging
property (padding rows, synthetic `value`, combined KRX+NXT feed, fixed 2024
universe) or a reader rule.

- Artifact: `~/work/herdr-artifacts/toss-phase2-staging-20260804-1105` (read-only)
- Load record: `~/work/herdr-artifacts/toss-phase2-load-20260805-1230` (read-only)
- Batch: `toss-phase2-staging-20260804T103028`; state `STAGING_ONLY_NOT_BACKTEST_INPUT`
- Review task: hk 7261. No DB connection, no broker or network call, no env file.
- Reader + contract added under `research/toss_phase2/` (`contract.py`, `read.py`)
  with synthetic-fixture tests only.

## 1. What is on disk

| measure | value |
|---|---|
| parquet files | 578,387 (all single row group) |
| sum of file sizes | 5,002,015,815 bytes (4.66 GiB; `du` reports 5.9 GB of allocated blocks) |
| rows | 115,636,230 |
| symbols with data | 198 (`data/symbol=<6-char KR short code>/`) |
| sessions | 1,129 distinct KST dates, 2021-12-20 … 2026-08-03 |
| symbol-days | 187,794 |
| manifest window / scope | 2021-12-20 … 2026-08-03, top-200 × 4.6y |
| page size | 200 rows; 577,994 files have exactly 200 rows, 393 are short pages |
| collection | `COMPLETED` 2026-08-08T15:37:11+09:00, 580,385 calls, 0 HTTP 401/429 |
| load record | `source_rows=23,740,532`, target `research.kr_candles_1m_toss`, `COMPLETED` |

The universe is `kr-intraday-corpus-v1/inputs/top200_1m_universe.csv`
(200 tickers, top 200 by 2024 mean `close*volume`, `SURVIVORSHIP_BIASED=TRUE`).
Its SHA-256 recomputes to the manifest value
(`e552ef8a…7d3b18`). Two universe symbols produced no directory because the
collector skipped them as delisted: `010620`
(`toss_stock_status_delisted:delist_date=2025-12-15`) and `012510`
(`…:2026-07-15`).

The inventory figure of ~6.2 GB is disk accounting; the sum of file sizes is
5.00 GB.

## 2. Method and limits

Everything below was measured offline from the two artifact directories, the
`research/toss_phase2` reader/contract, and one already-existing on-disk daily
file (`gptpro-kr-daily/krx_daily_5y.csv`, 300 tickers, 2021-07-21 … 2026-07-21)
used only as a cross-check. No DB, broker, HTTP, credential or env file was
touched; the daily CSV is not a sealed holdout.

- Full scans: parquet footer row counts for all 578,387 files; columns
  `time_utc, session_date_kst, session_segment, open/high/low/close, volume,
  value, is_padding, pre_nxt, batch_id, source, value_semantics, retrieved_at`
  for all rows (four-process streaming, one pass per aggregation).
- Deterministic sample for checksums: `random.Random(7261)`, 10% of files.
- The 10% SHA-256 sidecar was written outside git (`/tmp`); no data moved.

## 3. Integrity verification

**No per-file checksum manifest exists.** `manifest.json` hashes only the
universe CSV; `snapshot.json` records every frozen page's `size_bytes`,
`mtime_ns` and `row_count` but no digest. This review therefore verified the
available identifiers and produced its own sample digests:

| check | result |
|---|---|
| universe CSV SHA-256 vs manifest | match |
| load `snapshot.json` digest recomputed (same canonical JSON as the loader) | match (`adfc282c…8baa`) |
| snapshot fragments / rows | 118,737 pages, 23,740,532 rows |
| random 10% of files (57,838, seed 7261) | all decode; 0 multi-row-group; SHA-256 recorded outside git |
| sampled rows | 11,563,905 (10.003% of total) |
| sampled pages also in the load snapshot (11,816) | 0 size mismatches, 0 row-count mismatches |
| full footer scan | 115,636,230 rows — exactly the manifest total |
| fragment contract violations (required non-null, closed segments, symbol/source/batch uniformity, minute alignment, KST session date, finite/non-negative/coherent OHLC, `value == close*volume`, `is_padding == (volume == 0)`) | 0 rows, 0 pages |
| duplicate `(symbol, time_utc)` keys | 0 |
| `pre_nxt` non-null | 0 (all NULL, as declared) |
| distinct `batch_id`, `source`, `value_semantics` | 1 each |

The staging layout is append-only parquet pages whose metadata carry
`request_before` / `next_before` KST cursors. Initial pages use an **empty**
`request_before`; any reader that treats it as a timestamp will fail (the new
reader treats empty as unbounded).

## 4. Characterization

### 4.1 Time label = bar END, KST grid, `time_utc` in UTC

`time_utc` is the provider timestamp and it is the **bar END** (hk 1086:
`[timestamp − 1 min, timestamp)`). Evidence:

- When the full grid is returned, its labels are exactly `08:01 … 20:00` KST
  (`08:01–08:59`, `09:00–15:30`, `15:31–20:00`); a start-labelled grid would
  have to begin at 08:00 and end at 19:59.
- The `09:00` label is **100% padding on every symbol-day of the corpus**; the
  first traded bar is `09:01` or later, and the first traded bar's `open` equals
  the official daily open on 99.99% of 2022-11-23..2025-03-03 symbol-days (94.8%
  in the earlier provider window, which has its own defect — §4.7). A
  start-labelled 09:00 bar would carry the opening print; it never does.
- Padding rows carry the **previous close** in OHLC (e.g. 005930 2022-03-15:
  `09:00` placeholder `70,200` = prior close, first traded `09:01` open `69,800`
  = official open).
- `session_date_kst` equals the KST calendar date of the bar END for every row
  (0 mismatches, 115.6M rows), including the 23:01 UTC = 08:01 KST pre-market
  bars.
- The last grid label is `20:00` KST (bar `[19:59, 20:00)`), consistent with the
  declared NXT close; there is no `20:01` or `08:00` label.

Reader consequence: convert to bar START with `time_utc - 1 minute` before
joining `research.kr_candles_1m`/KIS minute bars (they store starts).

### 4.2 Day shapes and session completeness

Only six day shapes exist, and every present segment is complete — there are no
intra-segment holes anywhere in 187,794 symbol-days:

| shape (rows per segment) | symbol-days | meaning |
|---|---|---|
| `KRX_REGULAR 391 + NXT_PRE 59 + NXT_POST 270` | 128,157 | full 08:00–20:00 grid |
| `KRX_REGULAR 390` | 58,917 | regular-session-only grid (`09:01–15:30`, no 09:00 placeholder) |
| `KRX_REGULAR 330 + NXT_POST 270` | 378 | 10:00-open day with after grid |
| `KRX_REGULAR 330` | 144 | 10:00-open day, regular only |
| `KRX_REGULAR 390 + NXT_POST 270` | 126 | 2025-03-04 only: after grid, no pre-market rows |
| `KRX_REGULAR 330 + NXT_POST 60` | 72 | 2025-11-13 only: 10:00–16:30 session |

Special sessions observed (exchange calendar, not provider error):

- 2025-01-02 and 2026-01-02: KRX 10:00 open (`KRX_REGULAR` 330, `10:01–15:30`);
  NXT after-grid continues to 20:00 for eligible symbols.
- 2025-11-13 (CSAT day): 10:00 open, 16:30 close — `KRX_REGULAR` 330 plus
  `NXT_POST` 60 (`15:31–16:30`).
- 2025-03-04 (NXT launch day): no `NXT_PRE` rows; `NXT_POST` present.

A symbol-day with a missing segment is a **whole-segment** absence, never a
partial minute range. Do not assume “the regular session is 390/391 rows”;
derive it from the observed labels.

### 4.3 Segment labels are time-of-day only; KRX+NXT are combined

There is **no venue column**. `session_segment` is the KST clock label of the
bar end (`NXT_PRE` 08:00–09:00, `KRX_REGULAR` 09:00–15:30, `NXT_POST`
15:30–20:00 by clock); it never asserts an execution venue.

- Pre-2025 `NXT_PRE` rows are **100% padding** (zero traded minutes).
- Pre-2025 `NXT_POST` rows are almost all padding; the only traded minutes are
  6,001 (2022), 5,340 (2023) and 6,254 (2024) minute rows — consistent with KRX
  after-hours single-price prints being time-labelled `NXT_POST`, not with NXT.
- Real NXT activity appears only from 2025: first traded `NXT_PRE` minute
  2025-03-17; `NXT_POST` trade volume becomes continuous after launch.
- From 2025 the same `KRX_REGULAR` 09:00–15:30 window contains both venues'
  prints. Post-NXT, staged volume in that window exceeds the KRX-only daily
  volume (median daily/staged ratio 0.83, p95 1.13), i.e. roughly 17% of the
  window volume is NXT.

Therefore: no KRX-vs-NXT liquidity, venue-share or “NXT volume” claim is
derivable from this corpus.

### 4.4 Padding rows

| segment | rows | padding rows | padding rate |
|---|---:|---:|---:|
| `KRX_REGULAR` | 73,332,177 | 5,621,936 | 7.67% |
| `NXT_PRE` | 7,561,263 | 5,652,995 | 74.76% |
| `NXT_POST` | 34,742,790 | 26,437,056 | 76.09% |
| **total** | **115,636,230** | **37,711,987** | **32.61%** |

Padding is `volume == 0` exactly (0 semantic violations). It is a **provider
placeholder, not a missing bar**: OHLC repeat the previous close and must not be
read as prints, ranges or closes.

Minute-of-day profile (all symbol-days):

- `KRX_REGULAR`: `09:00` is 100% padding; `09:01` 3%; mid-session 2.5–6%;
  `15:28–15:29` 84%; `15:30` 25%.
- `NXT_PRE`: 69.8–100%; `08:57–08:59` always padding (outside NXT pre-market).
- `NXT_POST`: `15:31` 66%; `15:32` 100%; `15:33` 99%; `19:58–20:00` ~70%.

The `15:31` label is where the KRX closing print (15:30:00) lands; `15:32` is
always empty. This is provider assignment, not a gap.

### 4.5 `value` is synthetic

`value == close × volume` for **all 115,636,230 rows** with exact float equality
(0 mismatches, also 0 beyond 1e-12 relative tolerance). `value_semantics` is
`CLOSE_X_VOLUME_SYNTHETIC` on every row. It is not exchange-reported trade value
and inherits every volume defect described in §4.7.

### 4.6 No duplicates

The corpus is unique on `(symbol, time_utc)`: 0 duplicate rows in the full scan,
and every page is a contiguous slice of a descending `before` cursor. Any reader
that concatenates pages must still assert uniqueness (the helper does).

### 4.7 Volume / value defect before 2022-11-23 (the exclusion)

Cross-checking the stage-KRX-window volume against official daily volume
(300-ticker daily CSV; ratio = daily ÷ staged) shows a provider defect confined
to the first ~11 months:

| period | comparable symbol-days | median ratio | within ±10% | staged ≥ 2× daily | staged > 3× daily low |
|---|---:|---:|---:|---:|---:|
| 2021-12-20 … 2022-11-22 | 22,166 | 1.164 | 3.5% | 35.1% | 35.1% |
| 2022-11-23 … 2025-03-03 | 56,349 | 1.007 | 96.2% | 0.04% | 0.13% |
| 2025-03-04 … 2026-08-03 | 36,135 | 0.83 (combined feed) | 33.3% | 0.06% | 0.15% |

The first window is unusable in both directions (some symbols' staged volume is
orders of magnitude below daily — up to 25,320× — and others' is 2–260× above).
It is **symbol-day dependent, not a fixed scale factor**: 10 symbols are bad on
all 228 comparable days, 59 on some, 29 on none. The defect ends abruptly at
2022-11-22; from 2022-11-23 volume is share volume (median within 0.7% of daily).
The exact cause cannot be determined offline; the meta value behaves like a
different quantity, not a constant multiplier.

Post-NXT volume is *combined* volume, so the 0.83 median ratio is expected and
not a defect; it still cannot be split by venue.

`value` in the excluded window is equally unusable. OHLC prices are not affected
(§4.8).

### 4.8 Prices vs official daily (traded rows only)

Comparison after dropping padding rows, using the daily CSV (adjusted/rounded to
integers; relative tolerance 0.1%):

| period | days | open | high | low | close | all four |
|---|---:|---:|---:|---:|---:|---:|
| 2021-12-20 … 2022-11-22 | 22,166 | 94.8% | 98.2% | 98.3% | 94.9% | 88.1% |
| 2022-11-23 … 2025-03-03 | 56,349 | 99.99% | 99.94% | 99.92% | 99.66% | 99.65% |
| 2025-03-04 … 2026-08-03 (combined feed) | 36,135 | 99.6% | 94.0% | 95.5% | **46.3%** | 43.4% |

So prices (open/high/low/close) are trustworthy across the whole window — the
earlier provider window loses a few percent to its own defect, but OHLC still
reconciles on 88% of symbol-days. After NXT launch the 15:30 label is **not** the
official KRX close (combined feed / different closing print): 46% agreement. Do
not derive a daily close from this corpus for 2025+.

The four “zero exact match” symbols in an early pass were an artifact of
including padding rows and of the daily file's small adjustment factors; with
traded rows and tolerance they reconcile like the rest (the raw-vs-adjusted
difference is expected because Toss prices are unadjusted).

### 4.9 Symbols and identity

- 198 symbol directories, all `[0-9A-Z]{6}` KR short codes; no duplicate codes.
- 200-ticker universe: 2 delisted symbols skipped with recorded reasons (§1).
- 61 symbols start after 2021-12-20 because they listed later (e.g. 373220 from
  2022-01-27, 450080 from 2023-11-17, 387570 from 2024-12-26); the maximum is
  1,129 sessions (the full window), the minimum 388.
- No name column exists, so **renames/ticker changes cannot be detected** from
  the artifact. The universe is the 2024 top-200 liquidity selection, so both
  survivorship and post-2024 listing bias apply; no delisted-before-2024 names
  are present.

## 5. Why the DB copy (23,740,532) is a subset of the staged 115,636,230

The loader ran on 2026-08-05 against a **frozen snapshot of completed pages
taken while collection was still running**; collection finished 2026-08-08.

- `snapshot.json` created 2026-08-05T03:38:48Z: 118,737 completed fragments,
  35 symbols, 23,740,532 rows; digest verified; `completed_fragments_only=true`,
  `too_recent_files_excluded=241`, `partial_files_excluded=0`.
- `source_keys.sqlite3` (the loader's durable uniqueness proof) holds exactly
  23,740,532 `(time_utc_us, symbol)` keys for those 35 symbols.
- Per-symbol comparison: 34 of the 35 have their **entire** staged history in the
  DB copy (row counts and first dates equal); `005935` is cut at 2024-08-30
  (181,202 of 440,190 staged rows), the page in flight at snapshot time.
- The other 165 staged symbols (starting with the symbols collected after
  2026-08-05) are absent from that load. Their combined rows account for the
  remaining ~91.9M of 115.6M.

So the ratio is a snapshot/collection-order artifact, not filtering, dedupe or
a coverage rule. Per-extension, the load record's verification block
(`source_rows == target_rows == batch_rows == 23,740,532`, `duplicate_rows=0`)
and the later `og09-1m-coverage.json` (TOSS aux: 35 symbols, 23,740,532 rows,
2021-12-20 … 2026-08-03) agree.

The consult note `consult/2026-11-26/at-research-compute-and-store-fable52`
§11.5 says pi's current `research.kr_candles_1m_toss` holds 1,171,860 rows
(2026-07-21 … 09-29). That was **not verified here** (no DB access); if true, the
23.7M copy no longer exists in that table and must not be assumed loadable.

## 6. Spot checks

### 6.1 Against the DB copy (offline records only)

`source_keys.sqlite3` is the only on-disk value-level record of the DB copy's row
identities; `snapshot.json` gives each frozen page's row count. 20 symbol-days
(9 fully-loaded symbols × 2 varied dates, plus 005935 × 2):

| result | count |
|---|---:|
| symbol-days where staged keys (snapshot pages) == DB keys | 19 / 20 |
| missing / extra keys on those days | 0 / 0 |
| rows present outside snapshot pages | 0 |
| `005935 2023-06-15` | 390 staged keys, 0 in DB (cut at 2024-08-30) |
| `005935 2025-06-16` | 390 / 390 exact |

This includes padding rows: the DB copy contains the same padding placeholders.
It also confirms the §5 cut.

### 6.2 Against official daily bars (traded KRX rows only)

| symbol-day | staged open/high/low/close | daily open/high/low/close | daily/staged volume |
|---|---|---|---:|
| 005930 2022-03-15 | 69,800 / 70,100 / 69,500 / 69,500 | same | 75.76 (defect) |
| 000660 2022-07-20 | 103,000 / 104,500 / 101,000 / 102,000 | same | 5.84 (defect) |
| 000660 2023-05-10 | 87,200 / 87,700 / 86,300 / 86,900 | same | 1.00 |
| 035420 2022-05-10 | 208,000 / 209,000 / 203,500 / 205,500 | same | 0.98 |
| 247540 2023-08-14 | 316,500 / 325,500 / 307,000 / 318,000 | same | 1.01 |
| 005930 2025-04-07 | 53,300 / 54,100 / 53,100 / 53,300 | 53,300 / 54,100 / 53,100 / 53,200 | 0.93 (combined) |
| 005930 2026-06-15 | 342,500 / 344,500 / 334,000 / 336,500 | 342,500 / 344,500 / 334,000 / 337,000 | 0.81 (combined) |

Prices reconcile on every sample; volume reconciles only after 2022-11-22, and
after NXT launch the 15:30 close differs from the official (KRX-only) close.

### 6.3 Against documented Toss/KIS behaviour

- bar END and `[ts−1m, ts)` — matches hk 1086 (`docs/runbooks/kr-candles-1m-toss-collector.md` §2).
- combined KRX+NXT product, no venue key — matches the same contract.
- `value = close × volume`, `is_padding = volume 0` — matches the Phase-2 README.
- 15:30 candle / closing auction: pre-2025 close matches daily 98.9%; 2025+
  does not (46.3%), because the feed is combined — the documented “15:30 omits
  closing-auction volume” warning is directionally right but the stronger,
  measured statement is “the 15:30 label is not the KRX official close after
  NXT”.
- NXT launch: pre-market trade labels first appear 2025-03-17; launch-day
  (2025-03-04) has no pre-market grid. Treat pre-2025 NXT labels as clock-only.

## 7. Allowed uses

Approved:

1. **KR intraday replay / historical replay (e.g. hk 6039)** on the full window,
   with `bar_start = time_utc − 1 min`, padding rows dropped, and no
   venue-specific claim.
2. Minute-level price/range/volatility studies using traded rows only.
3. Intraday timing/structure studies (session shapes, first/last trade minutes,
   padding/coverage profiles) — padding is a provider placeholder, so coverage
   must be reported as “bars returned”, not “traded minutes”.
4. Volume/liquidity studies **from 2022-11-23 onward**, labelled as
   **combined KRX+NXT volume** for 2025+ (no venue split; expected to exceed
   KRX-only daily volume).
5. Cross-sectional intraday studies within the fixed 2024 top-200 universe, with
   explicit survivorship/listing-bias labelling.

Not approved / unsupported:

- Any volume-, value-, turnover- or liquidity-based signal in
  **2021-12-20 … 2022-11-22** without an independent per-symbol-day volume
  cross-check. Treat `value` the same way.
- KRX-vs-NXT venue share, NXT-only volume, or “NXT liquidity” claims anywhere.
- Daily OHLC/close derived from this corpus (use official daily bars); the 15:30
  label is not the KRX close after 2025-03.
- Using padding rows as trades, fills, ranges or official closes.
- `value` as exchange-reported trade value.
- Corporate-action-adjusted price work: prices are raw (`adjusted=false`).
- Any backtest that needs names outside the 2024 top-200 or delisted-before-2024
  names; the 2 skipped delisted symbols are absent.

## 8. Required reader rules

Enforced by `research/toss_phase2/contract.py` and `read.py`:

1. Validate every page against the frozen contract before exposing rows (page
   metadata: artifact state, source, value semantics, batch id, symbol; rows:
   required non-null, closed segment set, minute alignment, KST session date,
   finite/positive OHLC coherence, `value == close*volume`, padding semantics).
2. `time_utc` is the bar END. Derive `bar_start_utc = time_utc − 1 minute`;
   join bar-start consumers on that column, not on `time_utc`.
3. Drop `is_padding` rows for any price/volume/coverage calculation. Keep them
   only when measuring what the provider returned.
4. Never interpret `session_segment` as a venue. Pre-2025 `NXT_*` rows are
   clock-labelled placeholders; from 2025 the 09:00–15:30 window mixes venues.
5. Volume/value: usable from 2022-11-23; exclude 2021-12-20…2022-11-22 (or gate
   each symbol-day on an independent daily volume). Post-NXT volume is combined.
6. Do not treat the 15:30 close as the official close after 2025-03.
7. Do not assume a fixed 390/391-row session or a fixed 720-row day; read the
   observed labels and treat whole-segment absence as “not returned”.
8. Assert `(symbol, time_utc)` uniqueness when concatenating pages (the helper
   does); initial pages have an empty `request_before` cursor.
9. Label universe bias (fixed 2024 top-200; 198 symbols; 2 delisted skipped).

## 9. Reader helper

`research/toss_phase2/contract.py` — single definition of the staging contract
(constants + row/page validation). `research/toss_phase2/load.py` now imports the
constants and delegates `_validate_batch`, so loader and reader cannot diverge.

`research/toss_phase2/read.py` — offline reader:

```
staging_manifest(root)                       # validated manifest
symbol_universe(root)                        # sorted symbol partitions
iter_fragments(root, symbol, start, end)     # metadata-cursor page pruning
read_symbol(root, symbol, ...)               # validated, sorted by bar_start_utc
read_symbol_day(root, symbol, date, ...)     # one KST session
```

Options: `padding="drop"|"keep"|"only"`, `session_date=`, `start_utc=`/`end_utc=`
(half-open on the bar-END label, each bound applied independently and required to
be timezone-aware), `columns=`, `unique=True`. The result carries `time_utc` (bar
end) and `bar_start_utc` (bar start) derived in the page's own timestamp unit; an
empty window returns the same schema and projection. It never opens a DB, a
socket or a broker module.

Tests (synthetic parquet fixtures only): `tests/research/toss_phase2/test_toss_phase2_reader.py`
— bar-end→start conversion and ordering, padding modes, day filtering that skips
and does not validate other days, value/padding-manifest violations, duplicate
key rejection, empty initial cursor, symbol listing, and shared-constant checks.

## 10. Reproduction

```bash
# integrity (read-only): footer row counts for all files
python - <<'PY'
import json, pyarrow.parquet as pq
files = json.load(open('/tmp/hk7261/files.json'))
print(sum(pq.ParquetFile(p).metadata.num_rows for p, *_ in files))
PY
```

The review scripts lived outside git (`/tmp/hk7261`): `files.json` (index),
`row_counts.json` (footer scan), `sample_sha256.tsv` (10% digests),
`characterization.json`, `day_volume.json`, `day_ohlc.json`,
`day_traded_ohlc.json`, `spotcheck3_results.json`. Seeds are recorded above
(10% sample = `random.Random(7261)`; spot-check symbols = `random.Random(7261)`).

## 11. Known limitations of this review

- No per-file checksum manifest exists, so “verified checksums” means the
  identifiers that exist (universe hash, snapshot digest, page size/mtime/row
  counts) plus this review's 10% SHA-256 sample; it is not a full-file hash
  proof.
- The volume defect's cause is not determined; the boundary is measured from a
  300-ticker daily comparator, not from an exchange feed dump. Symbol-days with
  no daily row (30% in the first window) were not classified.
- No DB connection was made: DB-copy checks use the loader's `source_keys`
  index and snapshot, not the live table.
- No broker/network call was made: 2025+ combined volume/venue split and
  intraday correctness are asserted only against the daily file and the daily
  contract documents.
- Prices were compared with a daily file that is rounded/adjusted; agreement
  uses a 0.1% relative tolerance, not bit equality.
