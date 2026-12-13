# research minute store (hk 8885)

데스크톱 research Postgres(TimescaleDB, `127.0.0.1:35432`, db `research`)에 분봉을 쌓는 스키마와
기존 코퍼스 로더입니다. **pi 운영 DB가 아니며 AT alembic이 관리하지 않습니다.** 연결은 환경변수
`RESEARCH_PG_DSN`(Infisical `/research-db`)만 쓰고, 값은 어떤 출력·오류에도 찍지 않습니다.
KIS/Alpaca 같은 브로커 호출은 이 패키지에 없습니다(fetch는 fillwire 담당, fillwire가 같은 테이블에 씁니다).

## 명령

```bash
export RESEARCH_PG_DSN=...        # 값은 출력하지 않는다
uv run python -m research.minute_store init                      # schema.sql + compression.sql (멱등)
uv run python -m research.minute_store init --no-compression-policy
uv run python -m research.minute_store load-us-corpus --root ~/work/herdr-artifacts/us-intraday-corpus-v1 [--dry-run] [--limit N]
uv run python -m research.minute_store load-toss --root <toss-phase2-staging> [--symbols 005930,000660] [--dry-run] [--limit N]
```

- 압축 정책은 30일 지난 청크에만 걸립니다. **과거 데이터를 대량 적재한 뒤** `init`(압축 포함)을 실행하세요.
  이미 압축된 청크로 들어가는 insert는 느립니다. `init`은 반복 실행해도 안전합니다.
- `[unverified]` TimescaleDB 2.32.3에서 `compress_segmentby/compress_orderby` 옵션과
  `add_compression_policy`가 그대로 동작하는지는 이 PR에서 실행해 보지 못했습니다(desktop DB 접속 금지).
  첫 `init`에서 오류가 나면 `compression.sql`만 수정하면 됩니다.

## 테이블 (fillwire도 같은 컬럼을 씁니다 — 이름·타입 변경 금지)

모든 insert는 `ON CONFLICT (<unique key>) DO NOTHING`입니다. `time_utc`는 항상 **봉 시작** 시각(UTC)입니다.
`batch_id`는 `'%backfill%'`을 포함해야 합니다(DB CHECK; writer 계약의 과거 적재 표지).

### `kr_minute_bars` — unique `(venue, symbol, time_utc, source)`, hypertable(`time_utc`, 30일 청크)

| 컬럼 | 타입 | 의미 |
|---|---|---|
| `venue` | text | `KRX` \| `NXT` \| `COMBINED`(Toss 단일 피드) |
| `symbol` | text | KRX 6자리 코드 |
| `time_utc` | timestamptz | 봉 시작 (Toss는 봉 끝 − 1분으로 변환해 저장) |
| `session_date` | date | KST 거래일 |
| `open`,`high`,`low`,`close` | double precision | 반환된 값 그대로 |
| `volume` | double precision | |
| `value` | double precision NULL | 봉 단위 거래대금. 증명되지 않으면 NULL |
| `value_reason` | text NULL | `value`가 NULL인 이유 (예: `cumulative_chain_unproven`) |
| `value_basis` | text NULL | `KIS_ACML_DIFF`(누적 차분) \| `CLOSE_X_VOLUME_SYNTHETIC`(Toss) |
| `session_segment` | text | `session_segment_of` 어휘 (`KRX_REGULAR`, `KRX_AFTER`, `NXT_PRE`, `NXT_OVERLAP`, `NXT_POST`, `UNKNOWN`) |
| `source` | text | `KIS` \| `TOSS` |
| `adjustment` | text NULL | 가격 조정 기준(소스가 밝힌 대로) |
| `is_padding` | boolean NULL | Toss 거래량 0 placeholder 표지 |
| `venue_pure` | boolean | false = KRX·NXT 합산 피드(Toss, 2025-03-04 이후) |
| `batch_id` | text | `backfill` 포함 |
| `fetched_at` | timestamptz | 소스에서 받은 시각 |

### `us_minute_bars` — unique `(symbol, time_utc, source)`, hypertable(`time_utc`, 30일 청크)

| 컬럼 | 타입 | 의미 |
|---|---|---|
| `venue` | text | Alpaca SIP는 통합 시세라 `SIP` |
| `symbol` | text | DB 표기(`BRK.B`) |
| `time_utc` | timestamptz | 봉 시작 |
| `session_date` | date | America/New_York 거래일 |
| `open`,`high`,`low`,`close`,`volume` | double precision | |
| `trade_count` | bigint NULL | |
| `vwap` | double precision NULL | |
| `session_segment` | text | `US_PRE` \| `US_REGULAR` \| `US_POST` \| `UNKNOWN` |
| `source` | text | `ALPACA` |
| `batch_id` | text | `backfill` 포함 |
| `fetched_at` | timestamptz | |

### `backfill_manifest` — fillwire가 symbol × venue × day 한 번의 fetch마다 한 행 (append-only 이력)

`id`(bigserial), `source`, `tr_id`, `symbol`, `venue`, `day`(date), `status`(`ok`\|`empty`\|`error`), `reason`,
`rows`, `rows_inserted`, `calls`, `pages`, `rows_raw`, `rows_other_date`, `oldest_date_any`, `end_reason`,
`first_bar`, `last_bar`, `segments`(jsonb), `null_value`, `skipped_invalid`, `sha256`, `bytes`, `params`(jsonb),
`adjustment_basis`, `batch_id`, `fetched_at`. 재시도하면 같은 키에 새 행이 추가됩니다. resume은
`status IN ('ok','empty')`인 행을 완료로 봅니다(빈 날 `empty`와 실패 `error`를 구분).

### `load_manifest` — 로더가 파일(또는 심볼) 단위로 한 행씩 기록

`corpus`, `file_key`(코퍼스 루트 기준 경로 / `symbol=<code>`), `target_table`, `status`(`done`\|`error`),
`rows_expected`(parquet 푸터), `rows_read`, `rows_inserted`, `reason`, `batch_id`, `loaded_at`.

## 로더

공통: 파일 하나 = 재시작 단위. `load_manifest`에 `done`인 파일은 다시 읽지 않습니다. 파일이 실패하면 `error`
행을 남기고 다음 파일로 계속하며 종료 코드는 1입니다. 테이블 insert가 `ON CONFLICT DO NOTHING`이라
`load_manifest`를 잃고 다시 돌려도 중복이 생기지 않습니다(`rows_inserted`=0). 50,000행 단위 스트리밍입니다.
`--dry-run`은 DB 없이 읽기·검증·행 수만 계산합니다.

| 코퍼스 | 대상 | 행 수 검사 |
|---|---|---|
| `us-intraday-corpus-v1` | `<root>/dataset/freq=1m/**/*.parquet` → `us_minute_bars` (`ALPACA`/`SIP`) | 파일: 푸터 행 수 = 읽은 행 수. 전체: 모든 파일이 끝났을 때 적재 행 합 = `manifest.json`의 `phases[timeframe=1m].rows_exploration` (일부만 적재했으면 비교하지 않고 `partial_load_not_compared`) |
| `toss-phase2-staging` | `<root>/data/symbol=*/` → `kr_minute_bars` (`TOSS`/`COMBINED`) | 심볼: 읽은 행 ≤ 푸터 합(차이는 중복 제거 수로 `reason`에 기록), 모든 `session_date_kst`가 manifest 창 안, manifest `symbol_count` = 디스크 심볼 수. Toss manifest에는 행 합계가 없어 푸터 합이 기준입니다 |

- 🔴 **sealed holdout은 읽지 않습니다.** US 코퍼스는 `dataset/`만 읽고, 경로에 `holdout`이 있거나 어떤 행이든
  `session_date`가 holdout 창(2025-01-01~2026-07-31)에 들면 적재 전체를 중단(종료 코드 2)합니다. 그래서 이
  로더로는 2025-01 이후 구간이 DB에 들어가지 않습니다. holdout 해제는 오케스트레이터 결정이며 코드 경로가 아닙니다.
  (2026-08-01 이후 구간은 fillwire가 채웁니다.)
- US `session_segment`는 `session_segment_of("us", ...)`와 같은 라벨을 XNYS 달력(조기 폐장 반영)으로 벡터화해
  계산합니다(`segments.py`, 동등성 테스트 있음). 소스에 봉 단위 거래소가 없어 `venue`는 `SIP`입니다.
  `fetched_at`은 봉별 수신 시각이 아니라 코퍼스 `manifest.json`의 `generated_at`입니다.
- Toss: `volume`/`value`는 2022-11-23 이전에 주식 수가 아닌 경우가 있고, 15:30 봉은 종가 단일가 체결량이 빠져
  있으며 `value`는 `close × volume` 합성값입니다(`value_basis`로 구분). 적재할 때 걸러내지 않고 그대로 둡니다.
  `is_padding=true` 행도 모두 보존하므로 분석에서 필요하면 `WHERE NOT is_padding`을 쓰세요.
