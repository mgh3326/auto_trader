# 8730 데이터 유형별 테이블 모델 (제공자별 테이블 대신)

운영자 지시(12-11): 네이버에서 가져온다고 `naver_*` 테이블이 아니다. 테이블 이름은 데이터 유형이고,
제공자는 `source` 열이며, 값은 자연 그레인으로 쌓고, 제공자 응답 원문 덩어리는 저장하지 않는다.
`dr-8730-1` 답 A: 재무제표와 컨센서스는 소스가 주는 항목 전부를 항목 × 기간 값으로 저장한다
(`decision/2026-12-10/at-store-needed-only` 는 이 두 유형에서만 대체된다).
연구용 테이블은 백테스트 때문에 그대로 둔다(`decision/2026-12-11/at-db-ops-vs-research`).

이 PR은 **모델 문서 + 첫 조각(재무제표·컨센서스·수집 기록·애널리스트 리포트)** 이다.
나머지 유형은 아래 표의 후속 hk 로 한 번에 하나씩 옮긴다.

## 1. 공통 규칙

| 규칙 | 내용 |
|---|---|
| 이름 | 데이터 유형. 제공자 이름·페이지 이름을 테이블 이름에 넣지 않는다. |
| `source` | 제공자 열(`fnguide` 등). 같은 유형을 여러 소스가 채울 수 있고, 키에 들어간다. |
| 그레인 | 사실 하나 = (소스, 종목, 항목, 기간) 또는 (소스, 종목, 지표, 관측일). 제공자의 열 번호(`VAL1`…)는 저장하지 않는다. |
| 개정 | 추가 전용. 같은 사실의 값이 달라지면 `revision_seq + 1` 행을 더한다. 같은 값은 쓰지 않는다. UPDATE·DELETE·TRUNCATE 는 트리거가 모든 역할에 거부한다. |
| 시각(PIT) | `observed_date`(우리가 본 날), `first_received_at`(그 값을 처음 받은 시각), `created_at`(DB `clock_timestamp()`). 제공자 시각이 응답에 있으면 별도 열로 둔다. 읽는 쪽의 `known_at` = `GREATEST(first_received_at, created_at, 커밋 시각)`. |
| 결측 | 값이 없으면 `value IS NULL` + 닫힌 `value_reason`(`missing`·`unparsable`). 0으로 채우지 않는다. |
| 권한 | `at_app` SELECT·INSERT(+시퀀스), `at_factortrail_reader` SELECT, 둘 다 역할이 있을 때만(하드룰 18). |
| 백필 | `backfilled = true` 인 행은 옛 테이블의 원래 시각(`fetched_at`·`created_at`)을 그대로 가진다. 읽기 쪽 커밋 시각 검사는 백필 행을 면제한다(옛 행도 옛 시각에 이미 보였다). |

## 2. 유형별 대상 테이블

"이번 PR" 열이 `예` 인 것만 구현한다.

| 데이터 유형 | 대상 테이블 | 키(그레인) | 값 | 소스 열 | 제공자 시각 | 오늘의 테이블 → 처분 | 이번 PR |
|---|---|---|---|---|---|---|---|
| 재무제표·기간별 지표 | `financial_statement_values` | (source, symbol, category, account_code, account_name, account_group, qualifier, period_end, period_scope, revision_seq) | `value numeric`(+`value_reason`), `unit`, `digit` | `source` | 없음(기간 말일 `period_end`) | `fnguide_snapshots`(Finance·Invest 행) + `fnguide_values` → 백필 뒤 폐기 | 예 |
| 컨센서스 추정치 | `consensus_estimates` | (source, symbol, metric, lookback, observed_date, revision_seq) | `value numeric`(+`value_reason`), `unit`, `digit`, `source_label` | `source` | 없음 | `fnguide_snapshots`(Consensus 행) + `fnguide_values` → 폐기 | 예 |
| 수집 기록 | `collection_observations` | (source, dataset, page, symbol, observed_date) | `status`, `reason`, `row_count`, `fetched_at`, `source_url` | `source` | `fetched_at` | `fnguide_snapshots` 의 머리 열 → 폐기 | 예 |
| 애널리스트 리포트 목록 | `analyst_reports` | (source, symbol, report_hash) | 날짜·증권사·애널리스트·제목 | `source` | `report_date` | `fnguide_reports` → 폐기 | 예 |
| 목표주가·투자의견 | `analyst_target_prices` / `analyst_opinions` | (source, symbol, broker, report_date) | 목표가·의견 | `source` | 보고서 날짜 | `research_reports`(naver) 의 목표가, `analyst_consensus_snapshots`, Toss 의견 | 후속 hk (한 묶음) |
| 밸류에이션 | `market_valuation_snapshots` (이미 `source` 열이 있다. 목표 패턴) | (market, symbol, snapshot_date, source) | PER·PBR 등 | `source` | 없음 | 유지 | 아니오 |
| 투자자 수급 | `investor_flow` | (source, market, symbol, trade_date, investor, revision_seq) | 순매수 금액·수량 | `source` | `provider_at` | `investor_flow_snapshots`, `kr_market_investor_net(_revisions)`, `kr_market_investor_intraday`, `toss_investor_ranking_*`, `kr_program_trading_observations` | 후속 hk (수급 묶음) |
| 공매도 | `short_selling` | (source, symbol, trade_date, revision_seq) | 거래량·대금·비율 | `source` | `provider_updated_at` | `kr_short_selling_daily`, `krx_short_daily`, `kr_krx_short_balance_daily`, `kofia_*` 중 공매도 | 후속 hk (공매도·대차·신용 묶음) |
| 대차거래 | `securities_lending` | (source, symbol 또는 market, trade_date) | 체결·상환·잔고 | `source` | 〃 | `kr_securities_lending_daily`, `kofia_securities_lending_daily` | 후속 hk (같은 묶음) |
| 신용공여 | `credit_balance` | (source, symbol 또는 market, trade_date, series) | 신용융자·대주 잔고 | `source` | 〃 | `kr_credit_trades_daily`, `kofia_credit_balance_daily` | 후속 hk (같은 묶음) |
| 증시 자금 | `market_funds` | (source, trade_date) | 예탁금·미수금 등 | `source` | 〃 | `kofia_market_funds_daily`, `kr_market_deposit_credit` | 후속 hk (같은 묶음) |

처분은 모두 "백필 → 읽는 쪽 전환 → 쓰기 중단 → 하루 깨끗이 돈 뒤 DROP" 순서다. DROP 은 이 PR 의 범위 밖이다.

## 3. 이번 조각의 테이블

### `financial_statement_values`

기간별 회사 재무 수치 하나의 한 개정이다. 제공자가 한 페이지에서 주는 기간 표를 풀어 쓴 형태다.

- `category`: `income`·`balance`·`cashflow`(재무제표 세 표), `valuation_index`·`dividend`·`price_range`(투자지표 페이지의 기간별 지표). 한 표에 두는 이유는 그레인이 같기 때문이다(항목 × 기간 → 수치). 지표가 다른 소스에서 다른 그레인으로 오면 `financial_ratio_values` 로 나눈다(후속).
- `account_code`·`account_name`: 제공자 계정 코드와 이름(앞뒤 공백 제거). `parent_account_code`·`line_level`·`line_seq` 는 계층·표시 순서이며 키에 넣지 않는다(순서는 제공자가 줄을 끼워 넣으면 밀린다).
- `account_group`·`qualifier`: 같은 이름의 줄을 가르는 제공자 구분(투자지표의 그룹 코드, 주가 표의 최고/최저). 없으면 빈 문자열.
- `period_end`: 기간 말일(`2026/09` → 2026-09-30). `period_scope`: `annual`(회계연도) 또는 `interim`(최근 분기까지의 누적, 그리고 그 전년 동기). 제공자의 "(최근분기)"·"(전년동기)" 꼬리표는 `period_label` 에 원문으로 남기고 키에는 기간 말일만 들어간다. 전년 동기는 말일이 1년 전인 `interim` 행이다.
- 저장하지 않는 것: 전년동기대비(%)처럼 제공자가 계산해 주는 파생 열(저장된 기간 값으로 다시 계산할 수 있다). 기간 라벨이 없는 열의 값. 차트용으로 옮겨 쓴 블록(`*Chart`, `finDividend*`, `invStyleChart`, 행이 기간인 표). 이런 블록은 수집 요약의 `unmapped_sections` 로 센다.
- 값이 모두 비어 있는 계정 줄은 저장하지 않는다(옛 파서 규칙 그대로). 일부 기간만 비어 있으면 그 기간은 `value NULL` + `value_reason` 으로 저장한다 — "그 기간 열이 있었다"는 사실이 읽기 쪽 최신 기간 판정에 쓰인다.
- 개정: 수집 때 그 종목의 같은 사실의 최신 개정과 값(또는 사유)을 비교해 다를 때만 새 행을 쓴다. 제공자가 사실을 지워도 이 표는 지우지 않는다(마지막 값이 남는다).
- **[unverified]** 제공자 재무 표가 연결 기준인지 별도 기준인지 응답에 표시가 없다. 페이지 기본값(연결)으로 보이지만 확인하지 않았다. 확인되면 `account_group` 이 아니라 별도 열로 더한다.

### `consensus_estimates`

컨센서스 지표 하나를 한 관측일에 본 한 개정이다. `lookback` 은 제공자가 한 번에 주는 5개 열의 의미다:
`current`(현재), `1m_ago`·`3m_ago`·`6m_ago`·`1y_ago`(그 시점의 같은 추정치). 열 자리(VAL1~5)와 라벨의 대응은 수집기가 고정 표로 검사하고, 맞지 않는 라벨은 저장하지 않고 센다. `source_label` 은 제공자 라벨 원문이다(`current` 열의 라벨이 페이지에서 지표 이름("당기순이익")으로 오는 것을 그대로 둔다 — 옛 읽기 출력과 같게 하려는 것이며 의미를 가정하지 않는다).
추정이 가리키는 회계연도·분기는 응답에서 확인하지 못했다 **[unverified]** → 열을 만들지 않았다.

### `collection_observations`

수집 한 번(소스 페이지 하나)의 기록이다. 값 행은 바뀐 것만 쌓이므로, "그날 봤는가"와 "값이 있는 페이지였는가(`parsed` / `no_values` + 닫힌 사유)"는 이 표가 답한다. 신선도·`_missing_pages`·스크리너 입력 신선도가 이 표를 읽는다. `dataset` 은 대상 표(`financial_statements` / `consensus_estimates`), `page` 는 소스의 페이지 이름이다.

### `analyst_reports`

증권사 리포트 목록 한 건. 읽는 코드는 아직 없다. 옛 `fnguide_reports` 를 멈추면서 잃지 않으려고 옮겼다(후속 `analyst_target_prices` 묶음에서 다시 다룬다).

## 4. 읽는 쪽 시점 규칙

옛 읽기는 "관측일 ≤ 기준일, 시각 < 컷오프인 가장 최근 스냅샷 한 개"를 골랐다. 새 읽기는 **사실마다** 그 조건을 만족하는 가장 큰 `revision_seq` 를 고른다.

- 조건: `observed_date <= day`, `GREATEST(first_received_at, created_at) < cutoff`, 그리고 커밋 시각(`pg_xact_commit_timestamp(xmin)`, `track_commit_timestamp = on`)이 컷오프보다 앞서야 한다. 커밋 시각을 못 읽으면(`off`) 그 행은 보이지 않는다(옛 `_FNGUIDE` 와 같다). `backfilled` 행은 커밋 시각 검사에서 면제한다.
- 옛 읽기와 다른 점(알려진 차이): 스냅샷 하나가 아니라 사실별 최신이므로, 서로 다른 날에 바뀐 사실이 한 결과에 섞인다. 제공자가 이후 페이지에서 계정을 통째로 빼도 마지막 값이 남는다. 두 쪽 모두 같은 입력에서는 같은 결과이며 이는 픽스처 동등 테스트로 고정한다.

## 5. 옛 테이블과의 전환 순서 (이번 PR 안)

1. 새 테이블·쓰기 경로(`app/services/financial_data/`)·FnGuide 어댑터가 모든 항목을 새 테이블에 쓴다. 옛 `kept_items` 목록은 폐기한다.
2. 읽는 쪽(스크리너 입력, 후보 점수 비가격 입력, 컨센서스·펀더멘털 읽기 모델, 종목 상세 맥락)을 새 테이블로 옮긴다. 순수 계산은 자연 그레인 입력으로 다시 쓰고, 옛 계산을 얼린 사본과 같은 결과를 내는지 픽스처 동등 테스트로 확인한다.
3. 그 뒤 수집기는 옛 `fnguide_*` 에 쓰지 않는다. 백필 CLI(`scripts/backfill_financial_data.py`, 기본 드라이런)가 옛 행을 새 표로 옮긴다. 옛 스냅샷의 커밋 시각(값과 같은 트랜잭션일 때만)은 `source_committed_at` 에 남겨 커밋 기준 읽기가 같은 판정을 하게 한다. 증명할 수 없으면 NULL 이고 그 행은 커밋 기준 읽기에서 보이지 않는다.
4. 옛 테이블 DROP 은 한 번 깨끗이 돈 하루 뒤의 별도 작업이다.

### 배포 순서 (리뷰 반영)

읽는 쪽과 수집기가 한 이미지로 같이 바뀌므로, 새 표가 비어 있거나 덜 채워진 채로 승격하면 FnGuide 입력이 사라지거나 순서가 꼬인다. 수집기를 멈춘 구간에서 마지막 복사를 끝낸 뒤에만 풀어야 한다.

1. 마이그레이션 `20261211_hk8730_fin_data` 적용(코드보다 먼저).
2. 옛 코드와 옛 수집기가 도는 동안 백필: `scripts.backfill_financial_data --commit`. 이 단계는 시간을 벌기 위한 것이고 정합성의 근거가 아니다.
3. 수집기 DAG(`at-fnguide-consensus`)를 멈추고 진행 중인 실행이 끝나기를 기다린다(옛·새 수집기 모두 멈춘 상태).
4. 이미지를 승격한다. 새 수집기는 아직 멈춰 있다.
5. 마지막 백필 `--commit`, 이어서 `--commit` 없이 한 번 더 돌려 `missing_in_target = 0` 을 확인한다.
6. 수집기 DAG 를 푼다. 이 시점부터 새 수집기만 쓴다.

멈춘 구간에는 어느 수집기도 쓰지 않으므로 백필의 늦은 삽입이 새 관측을 가리거나 새 관측이 옛 관측을 가릴 일이 없다. 그래도 쓰기는 같은 종목 잠금(`pg_advisory_xact_lock`) 아래에서 이뤄지고, 사실의 판은 관측일 기준으로 판정·선택한다(`revision_seq` 는 유일성만). 값이 같아도 앞선 판이 커밋 증명이 없는 백필 행이면 증명이 있는 새 판을 추가한다 — 커밋 기준 읽기가 증명 없는 행을 보지 못하기 때문이다.

## 6. 후속 hk

| 묶음 | 내용 |
|---|---|
| 8755 | 목표주가·투자의견(`analyst_target_prices`·`analyst_opinions`), `analyst_reports` 읽기 |
| 8756 | 투자자 수급 → `investor_flow` |
| 8757 | 공매도·대차·신용 → `short_selling`·`securities_lending`·`credit_balance` |
| 8758 | 증시 자금 → `market_funds` |
| 8759 | 옛 `fnguide_*` DROP (한 번 깨끗이 돈 하루 뒤) |

(번호는 등록된 hk 작업이다. 8730 의 하위 작업.)
