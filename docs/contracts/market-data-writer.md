# Fillwire market-data writer

Auto Trader owns PostgreSQL DDL. Fillwire vendors
[`tables.json`](../../contracts/market-data/v1/tables.json) for schema compatibility
checks. Regenerate it from the repo root with
`uv run python -m scripts.export_market_data_schema`. The snapshot is keyed by
schema-qualified table name and records PostgreSQL column types, nullability,
and primary, unique and foreign keys.

## Connection and permissions

Use a dedicated login that inherits only `at_marketdata_writer`, with credentials
provisioned in Infisical outside this repository. The migration creates the
NOLOGIN group when the migration identity has role creation privileges. In a
split production deployment, a database administrator must create the NOLOGIN
group before Alembic runs as `at_migration_owner`. Downgrade revokes the migration's
grants and keeps the group for externally managed memberships. If a runner emits
`Market-data grants skipped`, the DBA must create the group and
have an authorized object owner replay this revision's grant DO block before
enabling Fillwire. Render this revision alone with Alembic `upgrade --sql` using
its parent-to-revision range. Apply only the DO block, leaving the Alembic
version record intact. Confirm the lookup and chart grants before enabling the
writer. `research.kr_auction_observations` is not in this revision's grant set:
the auction-observation revision (hk 7543) grants it in its own DO block and
emits the same warning when the group is absent, so its orphaned grants are
repaired by replaying that revision's DO block the same way.

The group has SELECT and INSERT on base chart tables, the KR auction minute
revisions and `research.kr_auction_observations`. It has schema USAGE and SELECT on the three daily revision tables,
the KR, US and Upbit symbol universes, and `public.operator_watchlist_current`.
The watchlist history and strategy registry stay outside the role.
For Fillwire `upbit-minute` holdings selection, it also has USAGE on schema
`review` and SELECT on `review.account_value_snapshots`; migration hk 8394 adds
and revokes these two ACLs. The SELECT is table-wide: any login inheriting
`at_marketdata_writer` can read every account row in markets `account`, `kr`,
`us` and `crypto`, including holdings, cash, reasons and FX values. This table
has no row-level security. The operator accepts this exposure under
`hk:doc decision/2026-12-04/at-desktop-jobs`:
this is a single-operator system, and desktop jobs may use the same DB
permissions as Pi; a scoped writer account is not used. `UPBIT_MINUTE_HOLDINGS_DSN`
uses this existing group for the latest Upbit account snapshot. Schema USAGE
does not grant access to other tables, but the table SELECT does expose all
rows described above. This does not add access to other tables, orders,
approvals, journals or execution ledgers.
Migration hk 9590 also grants `at_marketdata_writer` table-level `SELECT`
only on `public.level_plan_batches`, `public.level_plans`,
`public.operator_watchlist_history`, `public.strategy_stage_events`, and
`review.strategy_approvals`. The grant runs only when both
`at_marketdata_writer` and `fillwire_marketdata_login` exist; otherwise it
warns and skips. Downgrade revokes exactly these five table grants. It adds no
schema, write, sequence, schema-wide, or future-table privilege. If the
migration ran while either role was absent, provision the NOLOGIN group and
the dedicated `fillwire_marketdata_login` first. Render only this revision and
have an authorized object owner apply its two reader-grant `DO` blocks, leaving
the Alembic version record intact:

```sh
uv run alembic upgrade --sql 20261221_hk8989_draft_source_val:20261221_hk9590_reader_grants > /tmp/hk9590-fillwire-reader-grants.sql
```

The `review` schema `USAGE` needed for `review.strategy_approvals` comes from
hk 8394. Grant `at_marketdata_writer` to `fillwire_marketdata_login` with
`INHERIT TRUE`, then connect as that login and verify the five table SELECT
privileges, zero table write privileges and `review` schema `USAGE` before
enabling direct reads:

```sql
WITH approved(table_name) AS (VALUES
    ('public.level_plan_batches'), ('public.level_plans'),
    ('public.operator_watchlist_history'), ('public.strategy_stage_events'),
    ('review.strategy_approvals')
)
SELECT table_name,
       has_table_privilege(session_user, table_name, 'SELECT') AS can_select,
       has_table_privilege(session_user, table_name, 'INSERT') AS can_insert,
       has_table_privilege(session_user, table_name, 'UPDATE') AS can_update,
       has_table_privilege(session_user, table_name, 'DELETE') AS can_delete,
       has_table_privilege(session_user, table_name, 'TRUNCATE') AS can_truncate
FROM approved ORDER BY table_name;
SELECT has_schema_privilege(session_user, 'review', 'USAGE') AS can_use_review;
```
If this migration ran while either role was absent, provision
`at_marketdata_writer` and `fillwire_marketdata_login`, then render only this
revision and have an authorized object owner apply its two reader-grant `DO`
blocks, leaving the Alembic version record intact:

```sh
uv run alembic upgrade --sql 20261221_hk8989_draft_source_val:20261221_hk9590_reader_grants > /tmp/hk9590-fillwire-reader-grants.sql
```

The `review` schema `USAGE` needed for `review.strategy_approvals` comes from
hk 8394. Bind the login to `at_marketdata_writer` with `INHERIT TRUE`, then
connect as `fillwire_marketdata_login` and verify `review` schema `USAGE`, the
five table SELECT privileges and zero table write privileges using
`has_schema_privilege` and `has_table_privilege` before enabling direct reads.
**암호화폐 거래소 공지 개정(hk 9607)**은 `at_marketdata_writer`에
`public.market_event_revisions`의 SELECT·INSERT와
`public.market_event_revisions_id_seq`의 USAGE를 부여한다. append-only
트리거는 그대로 유지되며 해당 표에는 UPDATE·DELETE 권한이 없다.
`public.market_events`에서는 공지 upsert가 바꾸는 다음 열에만 UPDATE를
부여한다: `title`, `event_date`, `symbol`, `release_time_utc`,
`release_time_local`, `source_timezone`, `time_hint`, `status`, `source_url`,
`raw_payload_json`, `fetched_at`, `provider_created_at`, `provider_created_raw`,
`provider_updated_at`, `provider_updated_raw`, `updated_at`. 공지 정규화기는
이 열들 외에 `country`, `currency`, `company_name`, `importance`, publication
열 또는 `EVENT_FORMAT_FIELDS`를 보내지 않는다. `first_received_at`은 최초
삽입 시각이므로 UPDATE 권한에서 제외한다. 그룹 `at_marketdata_writer`와
전용 로그인 `fillwire_marketdata_login`이 모두 있을 때만 권한을 부여하며,
그렇지 않으면 `Market-data grants skipped` 경고 후 건너뛴다. BEFORE UPDATE
트리거는 `at_marketdata_writer` 구성원이고 슈퍼유저가 아닌 세션의 행 변경을
`upbit_notice`, `bithumb_notice`, `dart`, `finnhub`, `kis_ksd`, `benzinga` 원천에
한정하고 `source` 변경을 거부한다(hk 9911: 구성원 검사에 `NOT rolsuper`를 더했다.
슈퍼유저 세션은 `pg_has_role`이 항상 참이어서 이전에는 수집기의 다른 원천 갱신까지
막혔다). 따라서 이 목록 밖의 원천은 이 column-level UPDATE로 수정되지 않는다. 다운그레이드는
같은 표·열·시퀀스 권한과 이 트리거·함수를 회수한다. 마이그레이션은
`20261221_hk9607_notice_grants`다.

그룹 또는 전용 로그인이 마이그레이션 당시 없었다면 둘 다 준비한 뒤 해당
revision만 SQL로 렌더링하고, 권한 있는 object owner가 이 migration의 grant
DO block만 적용한다. Alembic version 기록은 바꾸지 않는다:

```sh
uv run alembic upgrade --sql 20261221_hk9590_reader_grants:20261221_hk9607_notice_grants > /tmp/hk9607-notice-grants.sql
```

hk 7715 base grant가 누락된 상태라면 이 revision보다 먼저 복구한다. hk 7715
DO block은 `has_any_column_privilege(..., 'UPDATE')` 검사를 하므로 hk 9607
column grant 이후에는 재생하지 않는다. 이때 권한 있는 owner가 아래의 승인된
base grants만 직접 적용한 뒤 hk 9607 DO block을 적용한다:

```sql
GRANT SELECT, INSERT ON TABLE public.market_events TO at_marketdata_writer;
GRANT USAGE ON SEQUENCE public.market_events_id_seq TO at_marketdata_writer;
```

**KR 뉴스 수집(hk 9626)**은 `at_marketdata_writer`에 수집 입력 테이블의
필요 열 SELECT, `public.news_articles`의 SELECT·INSERT 및 기사 내용·발행 시각
열 UPDATE를 부여한다. `news_articles_id_seq`에는 USAGE·SELECT를 부여한다.
`symbol_news_relevance`와 `news_article_related_symbols`에는 수집 열 INSERT와
각 conflict target 열 SELECT만 부여하고, ID sequence에는 USAGE를 부여한다.
관련성 INSERT에서 `status`와 judgment 열을 제외하므로 `status`는 테이블 기본값인
`pending`이 된다. `news_articles` trigger는 writer가 KR 행만 삽입·갱신하도록 제한한다.
두 링크 trigger는 writer의 링크 시장이 KR이고 연결 기사도 KR일 때만 insert를 허용한다.
`first_received_at` UPDATE와 두 연결 테이블의 그 밖의 SELECT는 포함하지 않는다.
그룹과 전용 로그인 `fillwire_marketdata_login`이 모두 있을 때만 적용하고,
없으면 경고 후 건너뛴다. 다운그레이드는 같은 권한과 trigger를 회수한다.
마이그레이션은 `20261221_hk9626_news_grants`다.

두 역할 중 하나가 없어 grants가 생략된 채 revision이 기록되면, 역할과 로그인을
준비한 다음 이 revision만 렌더링하고 권한 있는 object owner가 출력의 grant DO
block을 적용한다. Alembic version 기록은 바꾸지 않는다:

```sh
uv run alembic upgrade --sql 20261221_hk9610_mock_grants:20261221_hk9626_news_grants > /tmp/hk9626-kr-news-grants.sql
```

전용 로그인 `fillwire_marketdata_login`으로 접속해 KR 기사 insert·재시도와 두 링크
insert·재시도를 확인하고, 비-KR 기사 갱신이 trigger에서 거부되는지 확인한 뒤
writer를 활성화한다.

`fillwire_marketdata_login`에 `INHERIT TRUE`로 그룹을 부여하고, 그 로그인으로
접속해 표 권한과 UPDATE 열 권한을 확인한다. 다음 쿼리에서 표 수준 UPDATE와
DELETE, `first_received_at` UPDATE는 false여야 한다:

```sql
SELECT
    has_table_privilege(session_user, 'public.market_events', 'SELECT') AS can_select,
    has_table_privilege(session_user, 'public.market_events', 'INSERT') AS can_insert,
    has_table_privilege(session_user, 'public.market_events', 'UPDATE') AS table_update,
    has_table_privilege(session_user, 'public.market_events', 'DELETE') AS can_delete,
    has_column_privilege(session_user, 'public.market_events', 'title', 'UPDATE') AS can_update_title,
    has_column_privilege(session_user, 'public.market_events', 'first_received_at', 'UPDATE') AS can_update_first_received_at,
    has_table_privilege(session_user, 'public.market_event_revisions', 'SELECT') AS can_read_revisions,
    has_table_privilege(session_user, 'public.market_event_revisions', 'INSERT') AS can_insert_revisions,
    has_table_privilege(session_user, 'public.market_event_revisions', 'UPDATE') AS can_update_revisions,
    has_table_privilege(session_user, 'public.market_event_revisions', 'DELETE') AS can_delete_revisions,
    has_sequence_privilege(session_user, 'public.market_event_revisions_id_seq', 'USAGE') AS can_use_revision_sequence;
```

For Fillwire `upbit-minute` coverage receipts, migration hk 8998 grants
SELECT and INSERT on `public.upbit_minute_collection_coverage`. The grant is
conditional on the group: when `at_marketdata_writer` is absent the migration
warns `Market-data grants skipped` and grants nothing, and the DBA replays the
hk 8998 DO block as described above. Downgrade revokes exactly these two
privileges. The table's UPDATE/DELETE/TRUNCATE rejection triggers are
unchanged and the role receives no UPDATE or DELETE grant.
The role has SELECT and INSERT on `public.crypto_instruments` and USAGE on its
ID sequence for the seed path below. The hk 7715 revision grants SELECT and
INSERT on `public.market_events` and USAGE on its ID sequence. If the role was
absent when hk 7715 ran, restore only those two approved base grants as described
above; do not replay its guard block after hk 9607 because it rejects any
column-level UPDATE. hk 9607 separately limits its UPDATE columns and row source.
Daily revision ID sequences stay outside the role. Continuous aggregates,
including the existing hourly charts, are database-derived. Order, approval,
account, journal and execution-ledger objects are outside the role. Provision
the login with no other application memberships or inherited write grants.

### Fillwire 시장데이터 writer 열 권한 (hk 9631)

`20261221_hk9631_writer_grants`는 `at_marketdata_writer` 그룹과
`fillwire_marketdata_login`이 모두 있을 때 아래 열에 권한을 부여한다.
KR·US universe의 ORM INSERT는 생성자에서 생략한 기본값 없는 열에도 NULL을
명시한다. 두 KRX 공식 표는 INSERT 전용 트리거를 유지한다. DELETE, TRUNCATE,
시퀀스 권한은 부여하지 않는다. 다운그레이드는 아래 열 권한을 회수하며 기존
universe 표 수준 SELECT는 유지된다.

| 표 | SELECT | INSERT | UPDATE |
| --- | --- | --- | --- |
| `public.kr_symbol_trading_flags` | `symbol`, `category`, `state`, `raw_code`, `reason_code`, `effective_date`, `source`, `observed_at` | `symbol`, `category`, `state`, `raw_code`, `reason_code`, `effective_date`, `source`, `observed_at` | `state`, `raw_code`, `reason_code`, `effective_date`, `source`, `observed_at`, `updated_at` |
| `public.krx_official_daily` | `symbol`, `session_date` | `symbol`, `session_date`, `market`, `name`, `open_price`, `high_price`, `low_price`, `close_price`, `volume`, `trade_value`, `market_cap`, `listed_shares`, `full_day_zero_volume`, `field_reasons`, `source`, `first_received_at` | 없음 |
| `public.krx_official_daily_market_completions` | `session_date`, `market`, `first_received_at` | `session_date`, `market`, `first_received_at`, `row_count`, `rejected_count` | 없음 |
| `public.kr_symbol_universe` | `symbol`, `name`, `exchange`, `nxt_eligible`, `is_active`, `sector_id`, `sector_updated_at`, `security_type`, `is_common_share`, `listing_status`, `list_date`, `delist_date`, `shares_outstanding`, `leverage_factor`, `krx_trading_suspended`, `nxt_trading_suspended`, `isin`, `toss_master_updated_at`, `created_at`, `updated_at` | `symbol`, `name`, `exchange`, `nxt_eligible`, `is_active`, `sector_id`, `sector_updated_at`, `security_type`, `is_common_share`, `listing_status`, `list_date`, `delist_date`, `shares_outstanding`, `leverage_factor`, `krx_trading_suspended`, `nxt_trading_suspended`, `isin`, `toss_master_updated_at` | `name`, `exchange`, `nxt_eligible`, `is_active`, `updated_at` |
| `public.us_symbol_universe` | `symbol`, `exchange`, `name_kr`, `name_en`, `is_active`, `is_common_stock`, `sector_id`, `sector_updated_at`, `security_type`, `is_common_share`, `listing_status`, `list_date`, `delist_date`, `shares_outstanding`, `leverage_factor`, `isin`, `toss_master_updated_at`, `created_at`, `updated_at` | `symbol`, `exchange`, `name_kr`, `name_en`, `is_active`, `is_common_stock`, `sector_id`, `sector_updated_at`, `security_type`, `is_common_share`, `listing_status`, `list_date`, `delist_date`, `shares_outstanding`, `leverage_factor`, `isin`, `toss_master_updated_at` | `exchange`, `name_kr`, `name_en`, `is_active`, `updated_at` |
| `public.upbit_symbol_universe` | `market`, `quote_currency`, `base_currency`, `korean_name`, `english_name`, `market_warning`, `market_event`, `market_event_observed_at`, `is_active`, `created_at`, `updated_at` | `market`, `quote_currency`, `base_currency`, `korean_name`, `english_name`, `market_warning`, `market_event`, `market_event_observed_at`, `is_active` | `quote_currency`, `base_currency`, `korean_name`, `english_name`, `market_warning`, `market_event`, `market_event_observed_at`, `is_active`, `updated_at` |

역할 부재 경고와 함께 권한 부여가 건너뛰어진 경우 두 역할을 준비한 후 아래
명령으로 해당 리비전을 렌더링한다. 객체 소유자가 출력의 GRANT DO 블록을
적용하고 Alembic 버전 기록은 유지한다.

```sh
uv run alembic upgrade --sql 20261221_hk9626_news_grants:20261221_hk9631_writer_grants
```

컷오버 전에 전용 로그인으로 접속해 위 표의 권한을
`has_column_privilege(session_user, 표, 열, 권한)`으로 확인한다.
다음 예에서 첫 세 값은 true이고 나머지는 false여야 한다.

```sql
SELECT
    has_column_privilege(session_user, 'public.kr_symbol_universe', 'sector_id', 'INSERT') AS kr_orm_insert,
    has_column_privilege(session_user, 'public.us_symbol_universe', 'is_common_stock', 'INSERT') AS us_orm_insert,
    has_column_privilege(session_user, 'public.krx_official_daily_market_completions', 'row_count', 'INSERT') AS completion_insert,
    has_column_privilege(session_user, 'public.krx_official_daily_market_completions', 'row_count', 'UPDATE') AS completion_update,
    has_table_privilege(session_user, 'public.kr_symbol_universe', 'DELETE') AS can_delete,
    has_table_privilege(session_user, 'public.kr_symbol_universe', 'TRUNCATE') AS can_truncate;
```

### 2차 writer 권한 복구 (hk 9645)

역할 부재 경고가 발생하면 `at_marketdata_writer`와
`fillwire_marketdata_login`을 준비하고 이 리비전만 렌더링한다.

```sh
uv run alembic upgrade --sql 20261221_hk9631_writer_grants:20261221_hk9645_writer_grants
```

객체 소유자가 출력의 GRANT `DO` 블록만 실행한다. 출력에 포함된
`alembic_version` 갱신 구문은 제외하고 기존 리비전 기록을 유지한다.
컷오버 전에 `fillwire_marketdata_login`으로 접속해 블록의 각 열 권한을
`has_column_privilege(session_user, 표, 열, 권한)`으로, 각 시퀀스의
USAGE를 `has_sequence_privilege(session_user, 시퀀스, 'USAGE')`로 확인한다.
11개 표의 DELETE·TRUNCATE가 모두 false인지
`has_table_privilege(session_user, 표, 권한)`으로 확인한다.
투자자 스냅샷의 충돌 제약에 포함된 `market`, `symbol`,
`snapshot_date`, `source`에도 SELECT가 있어야 한다.

hk 9658는 Fillwire의 삽입 전용 급등·급락 writer에 `invest_momentum_event_snapshots`와 `invest_momentum_event_runs`의 실제 INSERT 열, 충돌 제약에 필요한 SELECT 열, 두 identity sequence의 USAGE를 조건부 부여하며 UPDATE·DELETE·TRUNCATE 권한은 추가하지 않는다. hk 9626이 이미 부여한 snapshots의 `symbol` SELECT는 hk 9658 downgrade에서 회수하지 않는다.

hk 9673(`20261222_hk9673_toss_master`)은 Fillwire Toss symbol master가 쓰는 KR·US universe metadata UPDATE 열과 `public.market_valuation_snapshots`의 PR #169 지정 SELECT·INSERT·UPDATE 열 및 ID sequence USAGE를 조건부로 부여하고, DELETE는 `trg_market_valuation_writer_toss_delete_guard`가 `at_marketdata_writer`의 삭제를 `source='toss_openapi'` 행으로만 제한한다며, `trg_market_valuation_writer_toss_write_guard`가 INSERT·UPDATE도 `source='toss_openapi'` 행(수정 전후 모두)으로만 제한한다.

hk 9679(`20261222_hk9679_fnguide_grants`)는 Fillwire FnGuide 수집기(hk 9671)가 hk 8730 append-only 다섯 테이블(`financial_statement_values`·`financial_statement_confirmations`·`collection_observations`·`consensus_estimates`·`analyst_reports`)에 PR #171 지정 SELECT·INSERT 열과 다섯 identity sequence의 USAGE·SELECT를 조건부로 부여하며 UPDATE·DELETE·TRUNCATE는 기존 append-only 트리거가 계속 거부하고 `kr_symbol_universe`는 hk 9631이 이미 필요한 열을 부여했으므로 이 마이그레이션은 건드리지 않는다.

## Stored tables and conflict targets

| Table | Conflict target |
| --- | --- |
| `public.crypto_candles_1m`, `public.crypto_candles_1d` | `(instrument_id, time)` |
| `public.kr_candles_1m`, `public.kr_candles_1d` | `(time, symbol, venue)` |
| `public.us_candles_1m`, `public.us_candles_1d` | `(time, symbol, exchange)` |
| `research.kr_candles_1m`, `research.us_candles_1m` (temporary bridge inputs), `research.kr_auction_minute_revisions` | `(time_utc, symbol, venue)` |
| `research.kr_futures_candles_1m`, `research.kr_candles_1m_toss` | `(time_utc, symbol)` |
| `research.kr_auction_observations` | `(symbol, session_date, phase, venue, tr_id, frame_sha256)` |
| `public.{kr,us,crypto}_candles_1d_revisions` | Generated `id` only. See daily revisions below. |
| `public.upbit_minute_collection_coverage` | `(market, covered_from, covered_until)` |

Insert base bars with `ON CONFLICT (<target>) DO NOTHING` under the listed
key. The equity minute receipt enrichment below attaches evidence to an existing key. A retry, provider overlap or historical catch-up preserves the first
committed row and its receipt metadata. Keep provenance and venue identity per
bar. Keep prices, sizes and values as exact decimals. Preserve NULL where a
provider supplies no optional value, and leave missing or unproven intervals
unfilled. Resolve US symbols in DB dot notation (for example, `BRK.B`). Use the
US universe for listing exchange and the KR universe for NXT eligibility.
Resolve crypto through `crypto_instruments` using `(venue, product, venue_symbol)`.
For Upbit spot, these are `upbit`, `spot` and an exchange symbol such as
`KRW-BTC`. For Upbit KRW recovery, seed a missing, verified spot instrument with
`ON CONFLICT (venue, product, venue_symbol) DO NOTHING`. Let the database
assign the ID, then resolve it using the same key. Reuse existing rows without
changing their metadata. For Binance and other lookup-only writer paths, report
and skip unresolvable identity. Operational KR/US minute collection targets the public tables. The US base
table uses `exchange` for the stored venue identity, including
`TOSS_INTEGRATED` and `KIS_DAY`.

## Operational equity minute cutover (hk 8715)

The public bases keep their original keys and UTC `time` column. The new
columns are `session_date_kst` (KR) or `session_date` (US), `session_segment`,
`source`, `retrieved_at`, and `batch_id`. NULL in these columns marks a legacy
row whose metadata is unknown. NULL `value` means no proven per-bar amount.
Chart cache fills use INSERT with DO NOTHING. They mark writes without
response-page evidence with a `backfill-legacy-minute-` batch. The collector
and HTTP ingest can attach a first evidenced receipt to an existing cache
or legacy key. The historical base OHLCV stays intact. When a collision occurs, the
evidenced OHLCV and value are stored as an exact numeric array in
`receipt_ohlcv`, paired with the source, session and receipt fields.
Receipt-aware readers use `public.{kr,us}_candles_1m_evidence`, which projects
those values together and hides synthetic cache receipt times.

The migration reconciles all research keys within the 90-day retention
window, including symbol/venue gaps before a market's latest public bar.
Install the cutover in a maintenance window because the copy holds source
writer locks until commit. The temporary bridges relay new research inserts
with the same receipt rules. The bridge functions run with their migration
owner and fixed search path. Their only writes are the two public bases.
Migration hk 8723 retires the bridges after Fillwire switches to direct public
writes. It renames the research minute hypertables and their existing 5m, 15m,
30m and 1h continuous aggregates with the suffix `_retired_8723` and preserves
their data. It revokes INSERT on the research minute tables from
`at_marketdata_writer`. Both public guard triggers continue to enforce
closed-minute cache inserts and first-receipt enrichment. The guard's
research-dependent rollback exception is removed.

For this retirement, the design session first applies
`alembic upgrade 20261214_hk8865_ft_minute_grants` to install the public
writer and reader grants (hk 8857 and hk 8865). It confirms Fillwire hk 8719
is deployed and obtains successful execution evidence from each deployed KR
and US minute writer showing that it writes directly to the corresponding
public minute table. New public receipts alone are insufficient because
the research bridge can produce them. It then confirms the Factortrail
hk 8720 reader is deployed and verifies that the deployed board
can read both KR and US minutes through the public stores as
`factortrail_board_login`. The board check must run against the deployed
reader because a reader using the old research names can pass a grant check.

After both checks, the design session runs
`alembic upgrade 20261214_hk8723_retire_bridge` during active KR or US minute
collection. Use these explicit revision targets for this rollout so the two
checks happen between the grants and retirement. The general
[migration step in the pi deploy runbook](../runbooks/pi-shiftgate-deploy.md)
targets head.

The migration locks each existing research minute table before checking its
receipt timestamps. It refuses if either table has a receipt newer than
30 minutes. Writers can supply older receipt timestamps, so the deployment
and public-read/write checks remain required. Rows committed while the
migration waits for the lock remain in the renamed table. When the migration
commits, revoking INSERT blocks subsequent writes through
`at_marketdata_writer`.

Migration hk 8857 grants `at_marketdata_writer` column-only `UPDATE` on
`public.kr_candles_1m` (`session_date_kst`, `session_segment`, `source`,
`retrieved_at`, `batch_id`, `receipt_ohlcv`) and `public.us_candles_1m`
(`session_date` in place of `session_date_kst`, plus the same five columns).
These are the columns the hk 8715 bridge's `ON CONFLICT (...) DO UPDATE`
rewrites; hk 8723 keeps the guard triggers in place. The grant has no table-wide
`UPDATE` and no grant on the OHLCV or `value` columns, so the writer cannot
`UPDATE` those columns directly. A `receipt_ohlcv` upgrade does pass through the
hk 8715 guard trigger, which can overwrite the OHLCV and `value` of an unproven
row (`batch_id` NULL, or `backfill`/`promote-`) once the bar is on or after
2026-11-17 UTC. That is the reconcile behaviour the guard was written for. The grant is conditional on the group:
when `at_marketdata_writer` is absent the migration warns `Market-data grants
skipped` and grants nothing, and the DBA replays the hk 8857 DO block as
described above. Downgrade revokes exactly these column grants.

The old image can insert an unproven cache row at a missing key after the
minute ends. Each public base rejects unbatched inserts for open minutes and
unbatched inserts carrying receipt evidence. The update fence allows one-time
receipt enrichment and discards other updates.
When first receipts arrive for unproven rows dated November 17, 2026 UTC or
later, the fence copies the proven prices into the chart base to repair any
legacy forming bar. Earlier chart values remain intact.

Downgrading hk 8723 restores the research names, the writer's INSERT grants,
the original bridge definitions and the old guard exception. The former
hk 8715 application rollback SQL is retired from operational scripts. Its
historical SQL remains a test fixture for the hk 8715 rollback behavior.

All eight public continuous aggregates keep their definitions and refresh policies.
After the backfill commits, refresh the copied windows before serving
historical charts. In psql with autocommit, run as the continuous-aggregate
owner. Each generated CALL runs in its own transaction.

```sql
\set ON_ERROR_STOP on
SELECT format(
    'CALL refresh_continuous_aggregate(%L, %L::timestamptz, %L::timestamptz)',
    format('public.%s_candles_%s', market, width),
    date_trunc('day', now() - interval '90 days', 'UTC'),
    now()
)
FROM (VALUES ('kr'), ('us')) AS markets(market)
CROSS JOIN (VALUES ('5m'), ('15m'), ('30m'), ('1h')) AS widths(width)
\gexec
```

Verify the continuous aggregates through `timescaledb_information.continuous_aggregates`
and compare qualifying public base rows with the refreshed buckets, including
US 2026-11-30 09:16–09:30 UTC. The US hourly chart retains its regular-session
filter. A bucket's `SUM(value)` can be partial when any base value is NULL.
The refresh command above covers the original cutover copy window.

## Operational minute retention and compression (hk 8937)

TimescaleDB compresses public KR, US, and crypto minute chunks after seven
days and drops chunks older than 365 days. KR segments by `(symbol, venue)`,
US by `(symbol, exchange)`, and crypto by `instrument_id`. Each groups one
series using its non-time conflict key and orders it by `time DESC`. All eight
public KR/US continuous aggregates also retain 365 days. Daily bars continue
to be retained indefinitely.

TimescaleDB 2.26 can insert and deduplicate late rows and update existing
rows in compressed chunks. A conflicting write can decompress matching data
for the row-level guard and unique check. The compression policy picks up
partially decompressed chunks again.

Downgrade removes the compression jobs, decompresses existing chunks, then
disables compression. Plan for time, locks, and disk space to rewrite the
chunks. Downgrade restores the 90-day equity minute and aggregate policies
and removes crypto minute retention. The next equity retention run can drop
chunks older than 90 days.

## Minute bars

Persist timezone-aware, minute-aligned UTC bar starts. The Toss combined
historical corpus has its own bar-end convention below. For equities and research futures, require bar start + 60 seconds + 10 seconds at or before the
collector request start. For incoming bars with receipt time, follow the HTTP
ingest check against the earlier of receipt time and writer time. Reject minute
starts before 2000-01-01 UTC and receipts that predate the start or are more than
five seconds ahead of the writer clock. The Upbit REST writer uses a two-second
margin, so bar start + 62 seconds must be at or before request start. Persist
only closed crypto bars with `is_closed = true`. Leave no-trade minutes absent.

Equity and research futures `retrieved_at` records first receipt, including on retries. Crypto
`source_event_at` records first response-page receipt for Upbit REST, and
`ingested_at` records database write time. The exchange's last trade
timestamp is distinct from both. Crypto minutes have no batch ID. The current
Upbit Python REST source tag is `upbit_rest_1m`. Fillwire Upbit REST recovery
uses `upbit_rest_recovery_1m`. Binance uses these tags:

| Binance product | Closed WebSocket kline | REST recovery |
| --- | --- | --- |
| Spot (`spot`) | `binance_sdk_ws` | `binance_rest_1m` |
| USD-M (`usdm_futures`) | `binance_usdm_ws` | `binance_usdm_rest_1m` |

Keep Binance products separate in instrument resolution. Use the kline open as
`time` and the kline close as `source_event_at`. Require the exchange's closed
flag for a WebSocket kline and the 62-second margin for REST. Crypto minute
`source` is a required text field. The writer contract defines these tags.

The direct writer validates session and receipt fields before attempting an
insert. PostgreSQL enforces the storage constraints in the schema snapshot.
The existing HTTP ingest still computes and validates its own fields when that
endpoint is used.

KR and US minute `source` is provenance only, checked by format
(`^[A-Z][A-Z0-9_]{1,23}$`, migration `20261213_hk8874_minute_src`,
applied to `public` and `research`). It is not a closed broker list: a bar
from NH, KB or another broker is the same exchange data and is stored with its
own label. Writers upper-case and trim the label. Readers must not assume a
closed source set. KR futures keeps its closed list `KIS|UNKNOWN`.
KIS KR cumulative value cannot stand in for an unproven
per-minute value. The integrated Toss US feed stores NULL for value. Futures
has no value or open interest column. Resolve the KIS futures contract from the
master and keep the canonical product and YYMM (for example, `MF200.2612`)
together with its resolved roll state.

Compute labels from bar start via the rules in
[`session_segment_of`](../../app/services/research_candles/session_segment.py).
The following windows include the start and exclude the end.

- **KR** uses the KST date and a verified XKRX trading session. KRX uses
  09:00–15:30 `KRX_REGULAR` and 16:00–20:00 `KRX_AFTER`. The DB venue spelling
  for NXT is `NTX`. Its windows are 08:00–08:50 `NXT_PRE`, 09:00–15:20
  `NXT_OVERLAP`, and 16:00–20:00 `NXT_POST`. Other or unproven windows are
  `UNKNOWN`.
- **US** uses ET with a 20:00 rollover to the next date. For `NASD|NYSE|AMEX`,
  use 04:00 to XNYS open for `US_PRE`, XNYS open to close for
  `US_REGULAR`, and close to 20:00 for `US_POST`, honoring holidays, early
  closes and DST. An authoritative Toss dayMarket window takes precedence
  as `US_DAY`. `TOSS_INTEGRATED` uses the Toss calendar windows exclusively.
  KIS DAY exchange codes `BAY|BAQ|BAA` map to `KIS_DAY` with `US_DAY` only
  inside a verified dayMarket window. Use `UNKNOWN` where a label cannot
  be established and never infer a listing venue for either overnight feed.
- **KR futures** uses 08:45–15:45 KST `FUT_DAY` on the trading date or
  18:00–06:00 `FUT_NIGHT` when the night starts on an XKRX trading date.
  The night session belongs to the next XKRX trading day within ten calendar
  days. Otherwise use `UNKNOWN` and NULL session date.
- **Toss KR combined corpus** (retired in hk 8657: the table and its writers were
  dropped; this paragraph and the `tables.json` snapshot keep the historical shape) was kept in `research.kr_candles_1m_toss` with
  `source = 'TOSS'`. This historical product uses the provider's bar-end
  timestamp as `time_utc`, one minute later than bar start. Match its
  mature-session cutoff (20:10 KST) and labels on that timestamp. 08:00 to before
  09:00 is `NXT_PRE`, 09:00 through 15:30 is `KRX_REGULAR`, and after 15:30
  through 20:00 is `NXT_POST`. These are time labels. Preserve provider
  padding via `is_padding`, keep unproven `pre_nxt` NULL, and use
  `CLOSE_X_VOLUME_SYNTHETIC` for the corpus value semantics.

Use one provenance batch ID per run. Existing conventions are
`session-minutes-{market}-{UTCcompact}-{8hex}`,
`minutes-ingest-{market}-{UTCcompact}-{8hex}`,
`futures-minutes-{UTCcompact}-{8hex}`, and `t1086-candles-1m:{run_id}`.
`UTCcompact` has format `YYYYMMDDTHHMMSSZ`. Producer IDs use 1–100 characters
from `[A-Za-z0-9._:-]`. Include `backfill` for historical backfills and preserve
the `promote-` prefix for promotions. Receipt-aware readers withhold first-receipt
claims for those batches.

## Revisions and daily bars

The KIS KRX auction writer keeps the original minute and at most one alternate
row in `research.kr_auction_minute_revisions`. An eligible correction has
positive volume, KIS J/KRX provenance, and a matching same-day base row
received before the request, excluding promotion and backfill bases. For a
request starting at 09:05–09:30 KST, eligible bar starts are 08:59–09:00
inclusive. For a request starting at 15:35–16:00, eligible starts are
15:19–15:30 inclusive. Request windows exclude the end. Persist the first
revision receipt as `revised_at` and use the normal conflict rule.

Store one daily bar per market date and partition using the Python daily
writer's time key. KR sync admits prior KST dates, after the 20:00 KST
settlement window. US requires a proven XNYS regular close, including early
closes. The crypto daily repository settles at the following UTC midnight.
Set `is_closed = true` for settled crypto bars. Use the established lowercase
daily source tags, including `kis`, `toss` (KR), `toss_fallback` and
`yahoo_fallback` (US), `upbit` (crypto), `kiwoom_live` (KR), and `alpaca_iex`
(US). Stamp `first_received_at` once on the first insert. The Python daily
repository stamps it and `ingested_at` from the same database statement time.
Leave historical NULL first receipts intact.

The existing Python daily revision transaction appends the prior and new
values, then updates the matching base row atomically. The revision's
`observed_at` equals the base row's new `ingested_at`.
`kind = 'confirmation'` requires equal values and a request after settlement
for a base last written before settlement. The Python batch convention is
`daily-upsert-{uuidhex}`. The generated revision ID is a surrogate and a
replayed INSERT with a new ID can duplicate a revision. During shadow
collection, Fillwire inserts settled daily bases.
`DailyCandlesRepository` publishes daily revisions. The cutover decision will
address base updates and revision inserts together.

## KR auction expected executions

The writer has SELECT and INSERT on `research.kr_auction_observations`.
Use the [hk 7543 collection contract](../agent-contracts/market-data-and-screener-contracts.md#kis-실시간-예상체결-관측-hk-7543)
for the per-record conflict key, KIS source fields, and receipt semantics.


## KR DART intraday

Fillwire inserts KR DART disclosure rows into `public.market_events` for every
category returned by `classify_dart_category(report_nm)`. Set `source = 'dart'`,
`market = 'kr'` and `source_event_id = rcept_no`. Use the receipt number as the
provider identity across categories and keep classification aligned with Python.
For each receipt, use a single READ COMMITTED transaction and acquire the
same lock as Python's `MarketEventsRepository._align_dart_identity` before
looking for the row:

1. Hash the UTF-8 bytes of `dart-identity`, one NUL byte and `rcept_no` with
   BLAKE2b configured for an 8-byte digest. Interpret the digest as a signed
   big-endian 64-bit integer. For `20261130000001` the key is
   `6982904960455201963`.
2. In its own SQL statement, acquire `pg_advisory_xact_lock(key)`. In a
   subsequent statement, check for a row with `source = 'dart'` and
   `source_event_id = rcept_no` across all categories and markets. If any row
   exists, skip insertion. The separate statement sees commits made while
   waiting for the lock.
3. If absent, insert with the conflict clause below and commit. Keep the lock
   through transaction end so concurrent Python and Fillwire attempts
   serialize on the receipt even when classification changes.

```sql
ON CONFLICT (source, category, market, source_event_id)
WHERE source_event_id IS NOT NULL
DO NOTHING
```

Match [`normalize_dart_disclosure_row`](../../app/services/market_events/normalizers.py)
for the event row. Use the valid KRX `stock_code` for `symbol` and follow the
normalizer's missing-symbol rules. Build `group_key` with `dart_group_key` and
`source_url` as `https://dart.fss.or.kr/dsaf001/main.do?rcpNo=<rcept_no>`. Redact
sensitive keys from `raw_payload_json` before insert.

Use the [hk 7434 receipt-time rules](../agent-contracts/market-data-and-screener-contracts.md)
for publication fields. Store a proven receipt minute from
`dsac001/search.ax` in `raw_payload_json.rcept_dt` as `YYYY-MM-DD HH:MM:00`
(KST) and leave all `published_*` columns NULL. When only the receipt date is
known, use `published_precision = 'date'`, set `published_date` to the receipt
date, and leave `published_at` and `published_offset` NULL. Stamp
`first_received_at` from the writer clock after receiving the list response.
Use the lock, lookup and INSERT sequence above on each retry. The writer role
has no DELETE grant on this table. Its only UPDATE privilege is the hk 9607
column grant, and the corresponding trigger rejects writer updates to DART rows;
the DART write path remains insert-only by contract. The 07:00 and 18:30 KST
Python collector continues to enrich rows through `MarketEventsRepository` and
preserves the stored `first_received_at` on conflict.

## Upbit minute holdings read (hk 8394)

The `fillwire upbit-minute` process reads the latest Upbit account snapshot
from `review.account_value_snapshots` using `UPBIT_MINUTE_HOLDINGS_DSN` in every
enabled mode. The hk 8394 migration grants the existing NOLOGIN group
`at_marketdata_writer` USAGE on schema `review` and table-wide SELECT on
`review.account_value_snapshots`. Any login inheriting the group can read every
account row in markets `account`, `kr`, `us` and `crypto`, including holdings,
cash, reasons and FX values; the table has no row-level security. The operator
accepts this exposure under `hk:doc decision/2026-12-04/at-desktop-jobs`,
which allows desktop jobs the same DB permissions as Pi in this single-operator
system and supersedes a scoped desktop writer account. Schema USAGE does not
itself grant access to other tables. The migration skips with a warning if the
role is absent and never creates the role or default privileges. Its downgrade
revokes both ACLs. Keep the holdings login scoped to this group and use the
Upbit snapshot account ID. The latest snapshot can lag intraday balance changes.

### 한국어 번역

`fillwire upbit-minute` 프로세스는 활성화된 모든 모드에서
`UPBIT_MINUTE_HOLDINGS_DSN`으로 `review.account_value_snapshots`의 최신 Upbit
계좌 스냅샷을 읽는다. hk 8394 마이그레이션은 기존 NOLOGIN 그룹
`at_marketdata_writer`에 `review` 스키마 USAGE와 이 표 전체의 SELECT를 부여한다.
그룹을 상속하는 로그인은 `account`, `kr`, `us`, `crypto` 시장의 모든 계좌 행과
각 행의 holdings·cash·reasons·FX 값을 읽을 수 있으며 이 표에는 행 수준 보안이
없다. 단일 운영자 시스템의 데스크톱 작업이 Pi와 같은 DB 권한을 쓸 수 있다는
운영자 결정 `hk:doc decision/2026-12-04/at-desktop-jobs`에
따라 이 노출을 허용한다(범위 지정 writer 계정은 사용하지 않는다). 스키마 USAGE
자체는 다른 표 접근을 허용하지 않는다. 역할이 없으면 경고 후 건너뛰며 역할이나
기본 권한은 만들지 않는다. 다운그레이드는 두 ACL을 취소한다.
보유 조회 로그인은 이 그룹만 상속하도록 제한하고 Upbit 스냅샷 계좌 ID를
사용한다. 최신 스냅샷은 장중 잔액 변경보다 늦을 수 있다.

### hk 9590 reader grants

hk 9590 마이그레이션은 `at_marketdata_writer`에
`public.level_plan_batches`, `public.level_plans`,
`public.operator_watchlist_history`, `public.strategy_stage_events`,
`review.strategy_approvals` 다섯 표만 table-level `SELECT`로 허용한다.
`at_marketdata_writer`와 `fillwire_marketdata_login`이 모두 있을 때만
권한을 부여하고, 하나라도 없으면 경고 후 건너뛴다. 다운그레이드는 이
다섯 표의 권한만 회수한다. schema, 쓰기, sequence, schema-wide 또는
향후 표 권한은 추가하지 않는다. migration을 건너뛴 경우 NOLOGIN 그룹과
전용 로그인 `fillwire_marketdata_login`을 먼저 준비한다. 아래 revision
범위만 SQL로 렌더링하고 권한이 있는 객체 소유자가 두 reader-grant `DO`
블록만 적용한다. Alembic 버전 기록은 그대로 둔다.

```sh
uv run alembic upgrade --sql 20261221_hk8989_draft_source_val:20261221_hk9590_reader_grants > /tmp/hk9590-fillwire-reader-grants.sql
```

`review.strategy_approvals`에 필요한 `review` schema `USAGE`는 hk 8394가
부여했다. `at_marketdata_writer`를 `fillwire_marketdata_login`에
`INHERIT TRUE`로 부여한 뒤 해당 로그인으로 접속해 다섯 표의 SELECT,
쓰기 권한 0개, `review` schema `USAGE`를 확인한다.

```sql
WITH approved(table_name) AS (VALUES
    ('public.level_plan_batches'), ('public.level_plans'),
    ('public.operator_watchlist_history'), ('public.strategy_stage_events'),
    ('review.strategy_approvals')
)
SELECT table_name,
       has_table_privilege(session_user, table_name, 'SELECT') AS can_select,
       has_table_privilege(session_user, table_name, 'INSERT') AS can_insert,
       has_table_privilege(session_user, table_name, 'UPDATE') AS can_update,
       has_table_privilege(session_user, table_name, 'DELETE') AS can_delete,
       has_table_privilege(session_user, table_name, 'TRUNCATE') AS can_truncate
FROM approved ORDER BY table_name;
SELECT has_schema_privilege(session_user, 'review', 'USAGE') AS can_use_review;
```
