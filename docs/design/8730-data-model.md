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
| 개정 | 추가 전용. 같은 사실의 값이 달라지면 `revision_seq + 1` 행을 더한다. 같은 값은 새 개정을 쓰지 않는다. UPDATE·DELETE·TRUNCATE 는 트리거가 모든 역할에 거부한다. 개정은 불변이며 "값이 무엇이었나"만 말한다. |
| 확인 | 값이 같아도 페이지를 받을 때마다 사실마다 **확인 행**(`financial_statement_confirmations`: 어느 관측이 어느 개정을 봤는가)을 하나 더한다. 값을 고르는 읽기는 개정 번호가 아니라 확인으로 고른다. |
| 시각(PIT) | `observed_date`(우리가 본 날), `first_received_at`(그 값을 처음 받은 시각), `created_at`(DB `clock_timestamp()`). 제공자 시각이 응답에 있으면 별도 열로 둔다. 읽는 쪽의 `known_at` = `GREATEST(확인한 관측의 fetched_at·created_at, 확인 행의 created_at, 확인한 쪽의 커밋 시각)`. 값 행의 시각이 아니라 **그 값을 본 관측**의 시각이 자격을 정한다. |
| 결측 | 값이 없으면 `value IS NULL` + 닫힌 `value_reason`(`missing`·`unparsable`). 0으로 채우지 않는다. |
| 권한 | `at_app` SELECT·INSERT(+시퀀스), `at_factortrail_reader` SELECT, 둘 다 역할이 있을 때만(하드룰 18). |
| 백필 | `backfilled = true` 인 행은 옛 테이블의 원래 시각(`fetched_at`·`created_at`)을 그대로 가진다. 옛 스냅샷의 커밋 시각은 관측 행(`source_committed_at`)에, 옛 값 행이 스냅샷과 같은 트랜잭션이었는지는 사실마다 확인 행(`legacy_cell_proven`)에 남긴다. 커밋 기준 읽기는 이 둘이 모두 증명될 때만 백필 확인을 쓴다(증명할 수 없으면 보이지 않는다). |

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
- 개정: 수집 때 그 종목의 같은 사실의 **그 관측일에 유효한** 개정(관측일이 같거나 앞선 것 중 가장 늦은 것)과 값(또는 사유)을 비교해 다를 때만 새 행을 쓴다. 같으면 새 행 없이 그 개정을 가리키는 확인 행만 쓴다. 개정 번호는 같은 종목의 쓰기를 직렬화하는 잠금 아래에서 다음 번호를 쓰고, 번호가 겹치면(있어서는 안 되는 일) 사실을 버리지 않고 페이지 트랜잭션을 중단한다. 제공자가 사실을 지워도 이 표는 지우지 않는다(마지막 값이 남는다).
- **[unverified]** 제공자 재무 표가 연결 기준인지 별도 기준인지 응답에 표시가 없다. 페이지 기본값(연결)으로 보이지만 확인하지 않았다. 확인되면 `account_group` 이 아니라 별도 열로 더한다.

### `financial_statement_confirmations`

한 수집 관측(`collection_observations` 한 행)이 한 사실의 한 불변 개정(`financial_statement_values` 한 행)을 봤다는 기록이다. 정상 페이지는 사실마다 하나를 쓴다(값이 안 바뀌었어도). 키는 `(observation_id, value_id)`.

- 왜 필요한가: 개정만 있으면 "100 → (사흘째에도) 100"의 사흘째 관측이 남지 않는다. 그러면 사이에 늦게 들어온 이틀째 120 이 사흘째 값이 되어 버리고, 증명 없는 옛 100 이 뒤의 증명된 100 을 가린다. 확인 행은 관측일 순서와 관측마다의 자격(수신·커밋)을 그대로 보존한다.
- `legacy_cell_proven`: 백필 확인에서만 값이 있다. 그 사실을 만든 옛 값 행이 모두 옛 스냅샷과 같은 트랜잭션이었을 때만 참(옛 읽기가 값마다 확인하던 조건). 살아 있는 확인은 NULL 이고, 그 자격은 이 행 자신의 `xmin` 커밋 시각이다.
- 백필 확인의 커밋 증명은 관측 행에 둔다: `collection_observations.source_committed_at`(옛 스냅샷의 커밋 시각; 추적이 꺼졌거나 보존되지 않았으면 NULL), `source_snapshot_id`(옛 스냅샷 번호; NULL 이면 살아 있는 수집). 그래서 값 행 하나가 달라도 페이지의 신선도와 나머지 사실은 영향을 받지 않는다.
- 부피: 사실 수(페이지당 수백) × 종목 × 날 만큼 좁은 행이 쌓인다. 값 행은 바뀔 때만 쌓이지만 확인 행은 매번이다. 보존 기간·압축은 이 PR 의 범위 밖이다.

### `consensus_estimates`

컨센서스 지표 하나를 한 관측일에 본 한 개정이다. `lookback` 은 제공자가 한 번에 주는 5개 열의 의미다:
`current`(현재), `1m_ago`·`3m_ago`·`6m_ago`·`1y_ago`(그 시점의 같은 추정치). 열 자리(VAL1~5)와 라벨의 대응은 수집기가 고정 표로 검사하고, 맞지 않는 라벨은 저장하지 않고 센다. `source_label` 은 제공자 라벨 원문이다(`current` 열의 라벨이 페이지에서 지표 이름("당기순이익")으로 오는 것을 그대로 둔다 — 옛 읽기 출력과 같게 하려는 것이며 의미를 가정하지 않는다).
추정이 가리키는 회계연도·분기는 응답에서 확인하지 못했다 **[unverified]** → 열을 만들지 않았다.

### `collection_observations`

수집 한 번(소스 페이지 하나)의 기록이다. 값 행은 바뀐 것만 쌓이므로, "그날 봤는가"와 "값이 있는 페이지였는가(`parsed` / `no_values` + 닫힌 사유)"는 이 표가 답한다. 신선도·`_missing_pages`·스크리너 입력 신선도가 이 표를 읽는다. `dataset` 은 대상 표(`financial_statements` / `consensus_estimates`), `page` 는 소스의 페이지 이름이다. 옛 스냅샷에서 옮긴 관측은 `source_snapshot_id`(옛 스냅샷 번호)와 `source_committed_at`(그 커밋 시각)을 가진다. 같은 페이지-날의 살아 있는 수집은 `source_snapshot_id` 가 NULL 이므로, 검증은 "재생된 것"과 "다른 쪽이 먼저 잡은 것"을 구별한다.

### `analyst_reports`

증권사 리포트 목록 한 건. 읽는 코드는 아직 없다. 옛 `fnguide_reports` 를 멈추면서 잃지 않으려고 옮겼다(후속 `analyst_target_prices` 묶음에서 다시 다룬다).

## 4. 읽는 쪽 시점 규칙

옛 읽기는 "관측일 ≤ 기준일, 시각 < 컷오프인 가장 최근 스냅샷 한 개"를 골랐다. 새 읽기는 **사실마다** 그 조건을 만족하는 가장 최근 **확인**이 가리키는 개정의 값을 고른다.

- 자격(확인 하나의 조건): 확인한 관측의 `observed_date <= day`, `GREATEST(관측의 fetched_at·created_at, 확인의 created_at) < cutoff`, 그리고 커밋 기준 읽기에서는 증명된 커밋 시각이 있고 `GREATEST(위 수신 시각, 커밋 시각) < cutoff` 일 것. 커밋 시각은 살아 있는 확인이면 `pg_xact_commit_timestamp(확인 행의 xmin)`(`track_commit_timestamp = on` 일 때만 호출; off 이거나 보존되지 않았으면 NULL), 백필 확인이면 `legacy_cell_proven` 이 참일 때의 관측 `source_committed_at` 이다. 증명 시각이 NULL 이면 `GREATEST` 가 NULL 을 무시해 수신 시각으로 떨어지지 않도록 먼저 NULL 로 거른다.
- 선택: 자격 있는 확인을 **먼저 거른 뒤** 사실마다 확인한 관측의 날짜가 가장 늦은 것(같으면 확인 번호)을 고른다. 아직 증명되지 않은 더 새 확인이 증명된 옛 확인을 가리지 않고, 개정 번호는 순서에 쓰지 않는다.
- 값이 같은 개정을 나중 관측이 다시 봤다면 그 값의 자격과 `known_at` 은 나중 확인의 것이다(값 행이 먼저 만들어졌어도).
- 영수 시각만 보는 읽기(컨센서스·펀더멘털 읽기 모델, 종목 상세 맥락)도 같은 관측 순서(`observed_date`, 확인 번호)를 쓴다. 이들은 커밋 시각을 요구하지 않는다.
- 옛 읽기와 다른 점(알려진 차이): 스냅샷 하나가 아니라 사실별 최신이므로, 서로 다른 날에 바뀐 사실이 한 결과에 섞인다. 제공자가 이후 페이지에서 계정을 통째로 빼도 마지막 값이 남는다. 두 쪽 모두 같은 입력에서는 같은 결과이며 이는 픽스처 동등 테스트로 고정한다.

## 5. 옛 테이블과의 전환 순서 (이번 PR 안)

1. 새 테이블·쓰기 경로(`app/services/financial_data/`)·FnGuide 어댑터가 모든 항목을 새 테이블에 쓴다. 옛 `kept_items` 목록은 폐기한다.
2. 읽는 쪽(스크리너 입력, 후보 점수 비가격 입력, 컨센서스·펀더멘털 읽기 모델, 종목 상세 맥락)을 새 테이블로 옮긴다. 순수 계산은 자연 그레인 입력으로 다시 쓰고, 옛 계산을 얼린 사본과 같은 결과를 내는지 픽스처 동등 테스트로 확인한다.
3. 그 뒤 수집기는 옛 `fnguide_*` 에 쓰지 않는다. 백필 CLI(`scripts/backfill_financial_data.py`, 기본 드라이런)가 옛 행을 새 표로 옮긴다. 옛 스냅샷의 커밋 시각은 관측 행의 `source_committed_at` 에, 옛 값 행이 스냅샷과 같은 트랜잭션이었는지는 확인 행의 `legacy_cell_proven` 에 남겨 커밋 기준 읽기가 옛 읽기와 같은 판정을 하게 한다. 증명할 수 없으면 NULL/거짓이고 그 사실은 커밋 기준 읽기에서 보이지 않는다.
4. 옛 테이블 DROP 은 한 번 깨끗이 돈 하루 뒤의 별도 작업이다.

### 배포 순서 (승격 전 게이트)

읽는 쪽 이미지는 승격과 함께 바뀌고 수집기 DAG 는 실행 시점에 배포된 이미지 다이제스트를 읽으므로, 새 표가 덜 채워진 채 승격하면 FnGuide 입력이 사라지고, 옛 수집기가 도는 동안 새 수집기를 열면 같은 페이지-날을 다른 쪽이 먼저 잡아 옛 스냅샷이 가려진다. **승격과 새 쓰기는 검증된 재생 뒤에만 열린다.** 순서를 바꾸지 않는다.

1. **추가형 스키마**: 마이그레이션 `20261211_hk8730_fin_data` 를 적용한다(코드보다 먼저). 옛 이미지가 계속 옛 표를 읽고 쓴다. 새 표 5개가 **비어 있는지** 확인한다 — 첫 컷오버의 재생은 빈 대상에서 시작한다. 이전 시도가 남긴 행이 있으면(다른 쓰기 경로로 만들어졌을 수 있다) 그 행을 "검증된 재생"으로 읽지 않는다. 비어 있지 않으면 중단하고 운영자가 원인을 정한다.
2. **옛 쓰기 정지·드레인**: 옛 FnGuide 쓰기 경로를 모두 멈춘다 — Dagu `at-fnguide-consensus` 시작 중지, 종목 상세 on-demand 수집(`research-minutes/latest-context` 의 FnGuide 요청 수집; 옛 API 의 `RESEARCH_MINUTES_INGEST_ENABLED` 를 끄거나 옛 API 를 멈춘다), 수동 `scripts.collect_fnguide_consensus` 금지. 진행 중인 쓰기가 끝나기를 기다린다: 실행 중인 수집 컨테이너 0, 옛 표에 쓰는 세션 0(`pg_stat_activity`), `max(fnguide_snapshots.created_at)` 가 정지 이후 더 변하지 않음.
3. **얼린 옛 입력 재생**: `scripts.backfill_financial_data --commit` 을 **승격할 이미지 다이제스트의 일회용 컨테이너**에서 돌린다(서비스인 API·Dagu 수집기는 승격 전까지 옛 이미지이고, 새 writer 를 서비스로 여는 일은 아직 없다). 옛 스냅샷은 종목별 관측 순서로 재생되고 새 관측 행에 옛 스냅샷 번호가 남는다. 중단되면 같은 명령을 다시 돌린다(이미 옮긴 페이지는 건너뛴다).
4. **검증(통과해야 승격)**: `scripts.backfill_financial_data`(드라이런)가 종료 코드 0 이어야 한다 — `missing_in_target`·`conflicting_in_target`(옛 스냅샷이 아닌 다른 쪽이 먼저 잡은 같은 페이지-날)·`missing_confirmations`·`missing_estimates` 가 모두 0. `commit_unproven`·`cells_unproven` 는 실패가 아니라 세어서 기록한다(그 사실은 옛 읽기처럼 커밋 기준 읽기에서 보이지 않는다). 이어서 대표 컷오프·현재 읽기 동등을 확인한다: 같은 날짜·컷오프로 옛 이미지 다이제스트와 승격할 새 이미지 다이제스트(둘 다 일회용 컨테이너)에서 `scripts.kr_screener run --all --date D --cutoff C`(드라이런, 쓰지 않는다)를 돌려 통과 종목과 FnGuide 지표를 비교한다(최근 거래일, 한 달 전, 분기 전환 직후 각각). 하나라도 다르면 승격하지 않는다. 페이지-날 존재만으로는 검증이 아니다.
5. **승격**: 검증이 통과한 뒤에만 이미지를 승격한다(읽는 쪽 전환). 수집기·on-demand 경로는 아직 닫혀 있다. 실패하면 옛 이미지·옛 수집기를 그대로 다시 열 수 있다(옛 표는 그대로다).
6. **새 쓰기 해제**: Dagu `at-fnguide-consensus` 를 풀고 on-demand 경로를 연다. 이 시점부터 새 writer 만 쓴다.

멈춘 구간에는 어느 쪽도 쓰지 않으므로 재생과 수집이 같은 페이지-날을 두고 다투지 않는다. 그래도 쓰기는 같은 종목 잠금(`pg_advisory_xact_lock`) 아래에서 이뤄지고, 사실의 값은 확인(관측일 순)으로 판정하므로 재생이 어떤 순서로 들어와도 읽기 결과가 같다. 이 PR 은 옛 표를 지우지 않는다.

## 6. 후속 hk

| 묶음 | 내용 |
|---|---|
| 8755 | 목표주가·투자의견(`analyst_target_prices`·`analyst_opinions`), `analyst_reports` 읽기 |
| 8756 | 투자자 수급 → `investor_flow` |
| 8757 | 공매도·대차·신용 → `short_selling`·`securities_lending`·`credit_balance` |
| 8758 | 증시 자금 → `market_funds` |
| 8759 | 옛 `fnguide_*` DROP (한 번 깨끗이 돈 하루 뒤) |

(번호는 등록된 hk 작업이다. 8730 의 하위 작업.)
