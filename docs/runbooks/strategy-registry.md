# 전략 레지스트리 CLI 런북 (hk 8223)

`scripts/strategy_registry.py`는 전략 레지스트리의 **실전 이전 단계**(backtest_passed, mock_running)를 기록하는 수동 CLI다. 실전(`live`) 단계는 이 CLI가 쓰지 않는다. 승격은 운영자 전용 경로(hk 8221)에서만 한다.

## 원칙

- 기본은 미리보기(dry-run)다. 데이터베이스에 연결하지 않는다.
- `--commit`일 때만 `append_strategy_event`로 기록한다. 쓰기는 `at_app` 권한의 비실전 함수 경로를 쓴다(`operator_write=False`).
- 이 CLI는 `--stage` 옵션이 없다. 단계는 명령이 정한다. `live`는 표현할 수 없고, 서비스 쪽에서도 `refuse_live`로 거부한다.
- 근거는 hk 문서 키(`evidence/<날짜>/<이름>`)로 남긴다. 키 형식이 아니면 거부한다.
- 스케줄러 등록, 주문 연결, 승인 경로와 연결하지 않는다.

## 명령

공통 옵션: `--strategy-id`, `--code-sha`(40자 또는 64자 소문자 16진수), `--market`(반복 가능: `kr` `upbit` `binance` `us_day`), `--price-input`·`--non-price-input`(반복 가능), `--commit`, `--database-url-env`(기본 `DATABASE_URL`).

### record-backtest — TradingView 또는 AT 재생 백테스트

```bash
uv run python -m scripts.strategy_registry record-backtest \
  --strategy-id TREND-TSMOM-v1 --code-sha <40자 blob SHA> --market binance \
  --price-input binance_usdm_4h_close \
  --evidence evidence/2026-12-03/tv-backtest-trend-tsmom-v1 \
  --metrics '{"trades":447,"profit_factor":"1.40","net_after_costs":"272.9","groups_passed":2,"groups_total":2,"source":"tradingview","budget":{"currency":"USDT","amount":"240"}}'
```

- `--metrics`는 JSON 객체다. 소수는 **JSON 문자열**로 쓴다(JSON 숫자는 거부). `NaN`, `Infinity`는 거부한다.
- 필수 키: `trades`(0 이상 정수), `profit_factor`(사후 비용 PF, 0 이상), `net_after_costs`(소수), `groups_passed`, `groups_total`(1 이상, `groups_passed` ≤ `groups_total`), `source`(`tradingview` 또는 `at_replay`).
- 선택 키: `budget` = `{"currency": "KRW"|"USDT", "amount": "<양수 소수>"}`. 메트릭 jsonb에만 들어가며 트리거는 읽지 않는다.
- 레지스트리 규칙(PF ≥ 1.2, 거래 ≥ 100, 묶음 절반 이상 통과)을 통과하면 `backtest_passed`로 기록한다.
- **통과하지 못하면 아무것도 기록하지 않는다.** 종료 코드 2, 출력에 `persisted: false`와 계산된 `metrics`를 함께 낸다. 실패 단계와 예산 열은 후속 마이그레이션 결정 사항이다.

### record-mock — 모의 주문 왕복

```bash
uv run python -m scripts.strategy_registry record-mock \
  --strategy-id TREND-TSMOM-v1 --code-sha <blob SHA> --market binance \
  --evidence evidence/2026-12-03/mock-<이름> \
  --metrics '{"round_trips":3,"net_after_costs":"300"}'
```

- `round_trips`는 1 이상이다. 기대 손익(`expectancy_after_cost`)은 `net_after_costs / round_trips`로 계산해 저장한다.
- `mock_running`으로 기록한다. 실전 후보 판정은 레지스트리 규칙이 따로 한다.

### register — 전략 식별자와 예산 검증

```bash
uv run python -m scripts.strategy_registry register \
  --strategy-id level-plan-v1 --code-sha <blob SHA> --market kr --market upbit \
  --budget 1500000 --budget-currency KRW
```

- 식별자, 코드 SHA, 시장(중복 금지), 입력 목록, 예산을 검증해 계획(plan)을 출력한다.
- **`--commit`은 아무 행도 쓰지 않는다.** 종료 코드 2, 출력에 `persisted: false`와 계획을 낸다. 이유: `strategy_stage_events`에 `backtest_pending` 단계와 `budget` 열이 없다. 결정 A(CLI만, 스키마 변경 없음)에 따른 현재 동작이다. 대기 단계와 예산 열이 필요하면 후속 추가형 마이그레이션으로 다룬다.
- KRW 예산은 3,000,000 KRW 이하여야 한다(이 CLI의 전략 예산 상한이다). 워치리스트 종목 예산 합계와 무관하며 워치리스트 시장 총예산 상한은 없다(hk 8499).

## 출력 형식

- 기록 또는 미리보기: `{"preview": ..., "persisted": ..., "event": {...}}` (commit 시 `version` 포함).
- 거부: 표준 출력에 `{"preview": true, "persisted": false, "refused": "<사유>", ...}`를 찍고 종료 코드 2. 사유는 운영자 문구다.
- 입력 오류: 표준 오류에 사유, 종료 코드 2. 데이터베이스 오류: 종료 코드 1, 예외 클래스 이름만 출력한다.

## 등록된 전략 (테스트 픽스처, DB 쓰기 아님)

- `TREND-TSMOM-v1`: Binance USD-M. 코드 SHA는 `app/services/brokers/binance/trend/constants.py`의 git blob ID다(`0a7dac2d4dccfb750ad16b7e25cddce600842f94`). 예산은 봉인 상수 `max_gross_notional_usdt`(240 USDT). 백테스트 근거는 TradingView 4h, 2 그룹(BTC·ETH), 거래 447, PF는 두 그룹 중 낮은 값 1.40, 사후 비용 순손익 272.9 USDT. 인샘플이며 가상 체결이다.
- `level-plan-v1`: 코드 SHA는 `app/services/level_plans/rules.py`의 git blob ID(`fa9035af5eb2fd8711186c47dc428824db8a7bc9`). 백테스트 근거가 없으므로 기록하지 않았다. 시장 `us`는 레지스트리 시장 집합에 있다(hk 8236).
  **승격 대상 id (hk 8354)**: 운영자가 승인할 전략 id는 이 픽스처 이름이 아니라 **`level_plan.level-plan-v2-rule-1`** 이다 — 계획 행과 E1 발급기 둘 다 그 id를 읽는다(`level_plans/trigger_rules.py:63`의 `RULE_VERSION`, `producer.py`의 `_strategy_live`, `level_plan_issuer.py`의 `RULE_PREFIX + row.rule_version`). 레지스트리 시장은 `us`(정규장)다. 이 id를 시장 `us`에 `live`로 올리면 워치리스트에 있는 정규장 `us` 매수 계획이 `mock_only=false`(live)로 저장되고 Toss 발급 대상이 된다. 픽스처 `level-plan-v1` 항목만 승격하면 계획은 계속 mock이고 발급은 `strategy_not_live`로 거부된다. 승격은 `scripts/strategy_registry.py` 가 아니라 보드의 승인 경로(hk 8221)로 한다.

픽스처의 코드 SHA는 테스트가 현재 파일 바이트와 대조한다. 파일이 바뀌면 테스트가 실패하며, 레지스트리 항목을 새 SHA로 다시 등록해야 한다.

## 검증

```bash
uv run pytest tests/scripts/test_strategy_registry_cli.py tests/services/test_strategy_registry.py -q
```

데이터베이스 트리거(READ COMMITTED 요구, 승격 규칙)는 CI의 DB 테스트가 본다. 이 로컬 테스트는 DB에 닿지 않는다.
