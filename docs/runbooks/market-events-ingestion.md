# Market Events Ingestion Foundation (ROB-128)

> Foundation PR. No Prefect schedule, no production backfill, no broker mutation.

## What this is

A per-day, idempotent ingestion pipeline for **market-wide events** (US earnings via
Finnhub, KR DART disclosures, with crypto event taxonomy ready for follow-up sources).
Drives the future "오늘의 이벤트" surface on `/invest/app`.

## Tables

* `market_events` — one row per scheduled / released event. Public schema.
* `market_event_values` — metric-level numeric data (eps, revenue, cpi, …).
* `market_event_ingestion_partitions` — per source/category/market/day state, so failed
  days are visible and retryable rather than silently skipped.

Python collector writes go through `app/services/market_events/repository.py::MarketEventsRepository`.
Fillwire's intraday DART inserts follow the [market-data writer contract](../contracts/market-data-writer.md#kr-dart-intraday).

## Idempotency

* Events with `source_event_id` (e.g. DART `rcept_no`) upsert on
  `(source, category, market, source_event_id)`.
* Events without (e.g. Finnhub earnings rows) upsert on
  `(source, category, market, symbol, event_date, fiscal_year, fiscal_quarter)`.
* Values upsert on `(event_id, metric_name, period)`.

Both keys are partial unique indexes — see migration
`alembic/versions/a7e9c128_add_market_events_tables.py`.

## CLI

```bash
# US earnings, one-day partitions, range looped internally
uv run python -m scripts.ingest_market_events \
  --source finnhub --category earnings --market us \
  --from-date 2026-05-07 --to-date 2026-05-14

# KR disclosures
uv run python -m scripts.ingest_market_events \
  --source dart --category disclosure --market kr \
  --from-date 2026-05-07 --to-date 2026-05-07

# Dry run (prints planned partitions, no DB writes)
uv run python -m scripts.ingest_market_events \
  --source finnhub --category earnings --market us \
  --from-date 2026-05-07 --to-date 2026-05-14 --dry-run
```

Recommended rolling window for the future Prefect schedule:
**today - 7 days through today + 60 days.**

## US earnings: range-aware ingestion (ROB-264)

`(source, category, market) == (finnhub, earnings, us)` is routed through
`ingest_us_earnings_for_range` in `app/services/market_events/ingestion.py`,
which issues **one** Finnhub `earningsCalendar` call for the full
`--from-date`..`--to-date` window and writes one partition row per day
(including zero-event days).

Already-succeeded partitions are skipped by default to preserve quota on
reruns. The CLI/orchestrator uses `partition.status='succeeded'` as the
authoritative skip signal — `event_count > 0` is NOT a substitute, because a
failed partition can still carry a non-zero `event_count` from an earlier
partial run.

### Safe recovery after a 429

If a daily run hits a Finnhub quota error, **do not** rerun the full rolling
window. Doing so reconsumes quota on already-succeeded dates and is likely to
hit 429 again before reaching the failed tail.

Recommended recovery paths, in order of preference:

1. **Narrow recovery for the failed tail after quota reset.** Rerun with a tight
   `--from-date`/`--to-date` covering just the failed partitions (look up
   the failed range in `market_event_ingestion_partitions` where
   `status='failed'` and `last_error LIKE '%FinnhubAPI%429%'`).
2. **Rerun the normal rolling window only if the failed range is unknown.**
   The range-aware path still makes one external Finnhub call for the missing
   span, while skip-already-succeeded preserves partition rows and avoids DB
   rewrites for completed dates.
3. **Force replay for a known-stale window.** Pass `--force` to reprocess
   already-succeeded partitions. This consumes quota for the full window and
   is only appropriate when the upstream data has been corrected.

### CLI examples

```bash
# Normal rolling window (already-succeeded dates are skipped automatically)
uv run python -m scripts.ingest_market_events \
  --source finnhub --category earnings --market us \
  --from-date 2026-05-11 --to-date 2026-07-17

# Force replay of an already-ingested range (consumes quota)
uv run python -m scripts.ingest_market_events \
  --source finnhub --category earnings --market us \
  --from-date 2026-05-11 --to-date 2026-05-17 --force

# Narrow recovery of a failed tail
uv run python -m scripts.ingest_market_events \
  --source finnhub --category earnings --market us \
  --from-date 2026-07-10 --to-date 2026-07-17
```

On a 429, the CLI exits with code `2` and prints a summary line whose JSON
includes `"error": "finnhub_quota_exceeded"` and `"aborted": true`. No
partition rows are mutated on the failed call; partition state from previous
successful runs is preserved as-is.

## Read API

* `GET /trading/api/market-events/today?on_date=YYYY-MM-DD&category=&market=&source=`
* `GET /trading/api/market-events/range?from_date=YYYY-MM-DD&to_date=YYYY-MM-DD&...`

Both return `MarketEventResponse` items including `held` and `watched` placeholder
flags (currently always `null` — see follow-ups).

## Env vars

| Var | Purpose | Already in `app/core/config.py`? |
| --- | --- | --- |
| `FINNHUB_API_KEY` | Finnhub earnings calendar | yes |
| `OPENDART_API_KEY` | DART disclosures | yes |

No new env vars introduced by this PR. Tests stub both with `DUMMY_*` values.

## Safety

* `raw_payload_json` columns are passed through `_redact_sensitive_keys` before write.
* No broker / order / watch / scheduling side effects.
* Failures record `partition.status = "failed"` with the error message and increment
  `retry_count`. The partition row is the canonical retry surface.
* Tests use `monkeypatch.setattr(...)` against `_fetch_earnings_calendar_finnhub` and
  the injected `fetch_rows` callable — never live API calls by default.

## Tests

```bash
uv run pytest tests/services/test_market_events_models.py -v
uv run pytest tests/services/test_market_events_taxonomy.py -v
uv run pytest tests/services/test_market_events_schemas.py -v
uv run pytest tests/services/test_market_events_normalizers.py -v
uv run pytest tests/services/test_market_events_repository.py -v
uv run pytest tests/services/test_market_events_ingestion.py -v
uv run pytest tests/services/test_market_events_query_service.py -v
uv run pytest tests/test_market_events_router.py -v
uv run pytest tests/test_market_events_cli.py -v

uv run ruff check .
uv run ruff format --check .
```

The DB-backed integration tests require Postgres at the test `DATABASE_URL`.

## Follow-ups (out of scope for this PR)

1. **Prefect deployment** for the rolling window. The CLI exposes a stable boundary
   (`scripts.ingest_market_events.run_ingest`) for the flow to call.
2. **Holdings / watchlist join** to populate `held` / `watched` flags. Today
   `MarketEventsQueryService` returns `None` for both. The expected surfaces are:
   * `held` ← `manual_holdings.ticker = market_events.symbol` filtered to the
     authenticated user's `broker_account_id`.
   * `watched` ← `user_watch_items.instrument_id` joined via `instruments.symbol =
     market_events.symbol`.
3. **Crypto sources** — the taxonomy already supports `crypto_exchange_notice`,
   `crypto_protocol`, `tokenomics`, `regulatory`. Implement Upbit / Bithumb /
   Binance notice fetchers as additional `ingest_*_for_date` functions and add
   them to `SUPPORTED` in `scripts/ingest_market_events.py`.
4. **Economic calendar** (`category="economic"`) — same shape, different source.
5. **`/invest/app` UI card** consuming the `today` endpoint.
6. **Calendar source coverage gaps** — see [`calendar-source-coverage.md`](./calendar-source-coverage.md) for the full gap matrix (KR holidays, dividends, IPO/subscription, forward KR earnings schedule, crypto majors) and the read-only freshness diagnostics (ROB-167).

## Economic events (ForexFactory, ROB-132)

ForexFactory weekly XML feeds are parsed per day and ingested as
`(source=forexfactory, category=economic, market=global)` rows.

### CLI

```bash
uv run python -m scripts.ingest_market_events \
  --source forexfactory --category economic --market global \
  --from-date 2026-05-13 --to-date 2026-05-13 --dry-run
```

Adds `currency` column to `market_events` (Alembic revision `c1a2b3d4`) so each
row records the affected currency (USD/EUR/JPY/...).

### Idempotency

`source_event_id` is derived as `f"ff::{currency}::{title}::{utc_iso_or_date}"` so
repeated ingestion of the same release upserts on `(source, category, market,
source_event_id)`. Times are converted from ET to UTC for storage; the original
ET wall-clock is kept on `release_time_local` and `source_timezone =
"America/New_York"`.

### Values

Forecast/previous/actual numeric values are stored on `market_event_values` with
`metric_name="actual"` and the inferred unit (e.g. `%`, `K`, `M`). When all
three are blank, no value row is written.

### UI

`/invest/app` Discover `TodayEventCard` consumes
`GET /trading/api/market-events/today` and filters client-side by `category`
into 전체 / 경제지표 / 실적 tabs.

### Freshness + rolling window (ROB-184)

ForexFactory publishes only `thisweek.xml` and `nextweek.xml`. The rolling
window any given run can serve is `[Mon of this ISO week, Sun of next ISO
week]` in ET. Dates outside that window cannot be ingested from FF.

**Partition `last_error` reasons introduced by ROB-184:**

| `last_error` | Meaning | Operator action |
| --- | --- | --- |
| `forexfactory_out_of_rolling_window` | Date is older than the current rolling-week start or further out than next-week end. | None: this is a structural upstream limit. |
| `forexfactory_rate_limited` | `nfs.faireconomy.media` returned 429 after retries. | Wait for the next scheduled run; consider lowering CLI parallelism. |
| `forexfactory_upstream_5xx` | Upstream 5xx after retries. | Re-run the partition manually after upstream recovers. |
| `forexfactory_network_error` | Transport / timeout error after retries. | Re-run; check ingest host network. |

**Cache:** in-memory per CLI run / per Prefect flow run. The CLI builds a
single `ForexFactoryWeeklyCache` and threads it through the per-day loop,
so a 14-day range fetches `thisweek.xml` and `nextweek.xml` exactly once
each.

**Approval gate for production activation:** the Prefect flow stub at
`app/flows/forexfactory_calendar_flow.py` is **not** scheduled. Activation
requires explicit 광현님 approval recorded in Linear/Discord:

1. `--dry-run` smoke from a deployed runner.
2. Approval token + 광현님 confirmation for non-dry-run.
3. Initial cadence: 4-hour Prefect schedule over `today..today+14`.

No production DB backfill ships with this PR. Any one-time recovery
(e.g., reingest a missing day inside the rolling window) follows the same
approval gate.

### Open follow-ups specific to economic events

- Production `--dry-run` smoke from a deployed runner before any
  non-dry-run ingestion.
- Prefect deployment for the rolling window (today-7 .. today+60). Activation
  is approval-gated per ROB-184 runbook section above.
- Joining `held` / `watched` flags is still a global ROB-128 follow-up.

## Handoff (when this PR is opened)

Include in the PR description / Linear comment:

* branch name + PR URL
* `alembic/versions/a7e9c128_add_market_events_tables.py` (migration filename)
* CLI invocation examples (above)
* tests + lint commands run, with output
* whether any live API calls were used (default: no)
* required env vars (above), with values redacted
* production migration / backfill cautions
* exact follow-up tasks for Hermes / Prefect (above)

---

## KR earnings (WiseFn, ROB-171)

WiseFn / WiseReport publishes a forward-looking KR 실적 발표 예정 schedule. We
ingest it as `(source=wisefn, category=earnings, market=kr)` and store rows in
the existing `market_events` table (no new tables, no DDL).

> **Posture:** PoC. Ships behind `WISEFN_EARNINGS_ENABLED=false` until the
> upstream contract is confirmed. CI / tests **never** call live; the fetch
> seam (`_fetch_calendar_payload`) raises `NotImplementedError` by default and
> tests inject fixture rows via `unittest.mock.patch.object` /
> `fetch_rows=AsyncMock(...)`.

### CLI

```bash
# Whole-month dry run (no DB writes, no live HTTP)
uv run python -m scripts.ingest_market_events \
  --source wisefn --category earnings --market kr \
  --month 2026-05 --dry-run

# Equivalent explicit range (still works)
uv run python -m scripts.ingest_market_events \
  --source wisefn --category earnings --market kr \
  --from-date 2026-05-01 --to-date 2026-05-31 --dry-run
```

`--month YYYY-MM` is a thin wrapper that expands to first..last day of the
month and is mutually exclusive with `--from-date/--to-date`. The per-day
`MarketEventIngestionPartition` shape is unchanged — monthly semantics live
entirely in the CLI.

When `WISEFN_EARNINGS_ENABLED` is unset / false, non-dry-run runs log a
warning and exit 0 without touching the DB.

### Idempotency

`source_event_id` is a deterministic string of the form

```text
wisefn::{stock_code}::{event_date_iso}::{fiscal_year}::{fiscal_quarter}
```

so repeated ingestion of the same scheduled release upserts on
`(source, category, market, source_event_id)` (partial unique index).
Re-running a month is safe — you should see partition rows flip
`pending → running → succeeded` and event rows update in place.

### Values

WiseFn rows describe the **schedule**, not realized eps/revenue. The
normalizer therefore returns an empty `value_dicts` list. Joining DART
quarterly filings to populate realized values is a follow-up.

### Env vars

| Var | Purpose | Default |
| --- | --- | --- |
| `WISEFN_EARNINGS_ENABLED` | Gate non-dry-run wisefn invocations | `false` |

No API key is consumed yet — the upstream client is not wired.

### Tests

```bash
uv run python -m pytest tests/services/test_market_events_wisefn_normalizers.py -v
uv run python -m pytest tests/services/test_market_events_wisefn_helpers.py -v
uv run python -m pytest tests/services/test_market_events_wisefn_ingestion.py -v
uv run python -m pytest tests/test_market_events_cli.py -v
```

### Follow-ups specific to ROB-171

1. **Upstream contract**: confirm WiseFn / WiseReport endpoint, auth posture,
   per-row schema, and ToS / scraping permissions. Replace the
   `_fetch_calendar_payload` `NotImplementedError` with a real `httpx.AsyncClient`
   call in `app/services/market_events/wisefn_helpers.py`. Pin the upstream
   schema in a docstring so future drift is caught by `normalize_wisefn_earnings_row`.
2. **Realized eps/revenue join**: once a quarterly DART filing arrives, link
   it to the `wisefn` schedule row (probably via `(symbol, fiscal_year, fiscal_quarter)`)
   so the realized numbers populate `market_event_values`. Currently the schedule
   row is informational only.
3. **Prefect deployment**: a monthly Prefect flow that calls
   `scripts.ingest_market_events.run_ingest` for the next two months at a low
   weekly cadence is the natural cadence (the schedule rarely changes mid-month).
4. **UI surface**: `/invest/calendar` already consumes
   `GET /trading/api/market-events/range`. Once `WISEFN_EARNINGS_ENABLED=true`
   in production, KR earnings will appear automatically — no UI change needed.

## KR DART disclosures: zero-filings guard + backfill (#1085)

### Zero-filings guard

`app/services/market_events/ingestion.py::_require_legitimate_dart_zero` runs
after row normalization, before `mark_partition_succeeded`:

| XKRX session status | upserted events | partition outcome |
| --- | --- | --- |
| `open` (trading session, including shortened sessions like the delayed-open first trading day of a year) | 0 | `failed` — `last_error` = "DART returned zero filings on confirmed XKRX trading session …" |
| `open` | >0 | `succeeded` |
| `closed` (weekend / KRX holiday / substitute holiday) | 0 | `succeeded`, `event_count=0` — a legitimate empty day |
| `unknown` (calendar cannot classify) | 0 | `failed` — `last_error` = "DART returned zero filings for …, but XKRX calendar classification is unknown; cannot distinguish a legitimate empty day from a broken DART scraper" |

"Zero" is measured on **upserted** events, not raw rows: a fetch that returns
only unparseable rows is still a zero-filings day. A `failed` partition stays
visible and retryable — the DART per-day path re-ingests every requested date
unconditionally, so the next run covering that date retries it automatically.

### Backfill CLI (desk-owned, after merge)

`scripts/backfill_dart_disclosures.py` is read-only against DART's public
`list_date_ex` scrape and writes only through
`ingest_kr_disclosures_for_date` (idempotent on `rcept_no` →
`source_event_id`). It re-ingests every date in the range unconditionally —
that is the point: it repairs partitions that were wrongly marked
`succeeded`/`event_count=0` on trading sessions before the guard existed.

Desk steps for the 2026-01-01..2026-07-21 repair (requires `OPENDART_API_KEY`
in the runtime env, i.e. run on the ingest host — never locally):

```bash
# 1) dry-run (default): per-day session/rows/parseable/partition/prediction
uv run python -m scripts.backfill_dart_disclosures \
  --from-date 2026-01-01 --to-date 2026-07-21

# 2) write
uv run python -m scripts.backfill_dart_disclosures \
  --from-date 2026-01-01 --to-date 2026-07-21 --commit

# 3) verify: trading days that still return zero stay failed on purpose
SELECT partition_date, status, event_count, last_error
  FROM market_event_ingestion_partitions
 WHERE source='dart' AND category='disclosure' AND market='kr'
   AND partition_date BETWEEN '2026-01-01' AND '2026-07-21'
   AND status='failed';
```

Exit codes: `0` = every processed day succeeded or is predicted to succeed
(including runs truncated by `--max-days`), `2` = at least one failed or
predicted-failed day, or the run stopped early on the call budget or the
consecutive-failure rule, `1` = CLI crash. A failed day means "DART
genuinely had nothing for a trading session" or "the scrape is still
broken" — either way it must not be flipped to `succeeded` by hand.

### Pacing, backoff, resume (#1097)

Motivation: on 2026-09-30 the un-retried backfill walked dates
2026-01-01..01-18 fine, then DART raised `ConnectionResetError(104)` on
01-19 and the CLI exited with an exception; an immediate rerun failed at
once — DART throttles rapid sequential calls, and the regular collector
shares the same API key. The CLI now paces, retries, and resumable-stops.

**Do not starve the regular collector.** Run the backfill **outside the
collector windows** — the daily `market events` Prefect deployment runs at
18:30 KST and 07:00 KST (Asia/Seoul); pick a quiet stretch away from those
slots, **keep the pacing default** (`--pace-seconds 1.0`, one DART call per
second at most), and bound each session with `--max-days` (e.g. 30) so a
single run never monopolizes the shared API key.

**Pacing and budget.** Every DART fetch — first attempt and retries alike —
waits `--pace-seconds` (default `1.0`) after the previous call.
`--max-calls` (default `1000`) is a hard global cap on DART fetch calls for
the whole run; exhausting it stops the run cleanly.

**Retryable faults.** Connection reset/refused/aborted, timeouts,
DNS/TLS-level transport errors, `requests`/`urllib3` connection-retry
errors, HTTP `429` and `5xx`, and the DART status codes OpenDartReader
raises as `ValueError({'status': ..., 'message': ...})` on its
official-API paths: **`'020'`** (request limit exceeded, 요청 제한 초과),
**`'800'`** (system maintenance), **`'900'`** (undefined server error).
These retry with bounded exponential backoff: `--retry-base-seconds`
(default `5.0`) doubled per attempt, capped at `--retry-max-seconds`
(default `60`), scaled by `[0.5, 1.5)` jitter, up to
`--retry-max-attempts` total tries per day (default `5`). Non-transient
faults — the other DART status codes (`'010'-'013'`, `'100'-'101'`), HTTP
4xx other than 429, and scrape-contract drift
(`DartResponseSchemaError`/`AttributeError` from an HTML error page) — are
never retried: retries cannot repair them.

No documented DART rate limit was found in this repo or in OpenDartReader's
docs; `1.0s` pacing is a conservative desk default, not a spec value.

**Failed days and clean stops.** A day that still fails after its attempts
is recorded `failed` with the reason (commit mode also writes the partition
row's `last_error` via the ingestion path) and the run continues — until
`--max-consecutive-failures` (default `3`) days fail in a row, when it
stops cleanly: a `stop:` line plus the JSON summary, no traceback, exit
code `2`.

**Per-day lines and the JSON summary.** Each day emits one line —
dry-run: `date session=… rows=N parseable=N partition=… action=… calls=N`;
commit: `date status=… events=N calls=N [error=…]`. The **last line is a
single-line JSON summary**: `succeeded`, `failed`, `failed_dates`,
`days_processed`, `days_remaining`, `consecutive_failures`, `stop_reason`
(`completed` | `max_days` | `consecutive_failures` |
`call_budget_exhausted`), `processed_through`, `next_from_date`,
`dart_calls`, `dart_retries`, plus the effective pacing knobs.

**Resume.** To continue exactly where a run stopped, rerun the same
command with `--resume-from <next_from_date>` (dates before `--from-date`
clamp; after `--to-date` is an error). Failed days are listed in
`failed_dates` and, in commit mode, `failed` partition rows — repair them
with a separate tight `--from-date/--to-date` run after the underlying
cause clears.

```bash
# resume after a throttling stop, bounded to 30 days per session
uv run python -m scripts.backfill_dart_disclosures \
  --from-date 2026-01-01 --to-date 2026-07-21 \
  --resume-from 2026-01-19 --max-days 30 --commit
```

### Scheduling additional DART runs (18:30 KST + next-day 07:00 KST)

The schedule definition for the daily market-events ingestion does **not**
live in this repository. The `daily market events` Prefect deployment is
defined in `robin-prefect-automations` (`market_events_ingestion.py`; see the
excluded-B table in `docs/runbooks/ncp-job-timers.md` (deleted in hk 6441) — it was deliberately
kept out of the `ops/ncp/systemd` migration (deleted in hk 6441) because its rolling-window and
notification behavior is not a static argv). This PR therefore adds **no**
scheduler wiring of any kind — merging it registers nothing.

Desk steps (all gated on operator decision **hk 1084** — do not run without
that approval on record):

1. In `robin-prefect-automations`, on the `daily market events` deployment
   (`market_events_ingestion.py`), add two schedules: `30 18 * * *` and
   `0 7 * * *`, `timezone="Asia/Seoul"` — the deployment already computes the
   KST rolling window per run, so the 18:30 run picks up post-close filings
   and the next-day 07:00 run re-covers the previous day plus overnight
   filings. Re-ingestion is idempotent, so overlapping windows are safe.
2. After redeploying, confirm the deployment's next scheduled run times show
   both new KST slots, then confirm `market_event_ingestion_partitions` rows
   for the covered dates reach `succeeded`/`failed` as expected — a `failed`
   row with the zero-filings `last_error` above is the intended failure mode,
   not a scheduling bug.

## 정리 대상 트리플 (hk 5751)

`(tradingview, economic, global)`·`(forexfactory, economic, global)`·`(wisefn, earnings, kr)` 행과 그 파티션은 `scripts/prune_nonprice_history.py --only market_events` 로 정리된다. 정리 뒤 같은 트리플을 다시 적재하면 새 행이 생긴다. 절차는 `docs/runbooks/nonprice-history-prune.md`.
