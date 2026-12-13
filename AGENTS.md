# AGENTS.md

이 파일이 이 레포의 유일한 에이전트 진입점이자 정본이다. Codex 등 모든 에이전트가 이 파일을 읽고,
Claude Code는 한 줄 스텁 `CLAUDE.md`(`@AGENTS.md`)를 통해 같은 파일을 읽는다. 에이전트 지침은 여기에만 쓴다 —
`CLAUDE.md`에 내용을 추가하지 마라.

## 프로젝트 개요

AI 기반 자동 거래 분석 시스템으로, 다양한 금융 데이터를 수집하고 out-of-process MCP consumer(claude 세션 등)를 통해 투자 분석을 제공합니다.

**주요 특징:**
- 다중 시장 지원: 국내주식(KIS), 해외주식(KIS/Yahoo Finance), 암호화폐(Upbit)
- 다중 시간대 분석: 일봉 200개 + 분봉(60분/5분/1분)
- AI 분석: out-of-process MCP consumer(claude 세션 등)가 담당 (런타임은 in-process LLM provider 미탑재 — ROB-501 가드)

## 핵심 명령어

플릿 세션(스폰된 워커, 디자인 세션, 리드 세션)은 테스트·DB·호스트 규칙에 스폰 프리앰블의 `Host safety (fleet-v1)` 블록을 따른다. 아래 명령은 사람과 CI를 위한 것이다.

### 테스트
```bash
make test                         # 모든 테스트 실행
make test-unit                    # 단위 테스트만
make test-integration             # 통합 테스트만
make test-cov                     # 커버리지 리포트 포함
uv run pytest tests/test_*.py -v -k "test_name"  # 특정 테스트만
```

### 코드 품질
```bash
make lint                         # Ruff + ty 검사
make format                       # Ruff로 코드 포맷팅
make typecheck                    # ty 타입 체킹
make security                     # bandit, safety 보안 검사
```

### 데이터베이스
```bash
# 마이그레이션 생성 및 적용
uv run alembic revision --autogenerate -m "migration message"
uv run alembic upgrade head

# 마이그레이션 롤백
uv run alembic downgrade -1

# 현재 버전 확인
uv run alembic current
```

### 개발 도구
```bash
python manage_users.py list                 # 사용자 권한/상태 확인
python websocket_monitor.py --mode both     # 통합 WebSocket 모니터링
python kis_websocket_monitor.py             # KIS WebSocket 모니터링
python upbit_websocket_monitor.py           # Upbit WebSocket 모니터링
```

## 작업 시작 전 필독 계약

작업을 시작하기 전에 이 파일 전체와 아래 계약 파일 전부를 읽어라. 관심 기능만 골라 읽는 것은 허용되지 않는다.

@docs/agent-contracts/mcp-and-analysis-contracts.md
@docs/agent-contracts/broker-and-ledger-contracts.md
@docs/agent-contracts/market-data-and-screener-contracts.md
@docs/agent-contracts/approval-and-shadow-contracts.md
@docs/agent-contracts/data-model-and-symbol-contracts.md
@docs/agent-contracts/developer-reference-contracts.md

필독 파일 중 하나라도 없거나 읽을 수 없으면 작업을 중단하라. 찾아보기 표는 탐색 보조일 뿐 필독 면제가 아니다. 문서 속 예시 명령은 실행 승인이나 운영 권한을 부여하지 않는다.

## 작업 방식 (robin-mode)

비자명한 작업은 rstack의 `robin-mode` 스킬로 한다: 목표 재진술 → 데이터 형태 → 닫힌 Acceptance 목록 → 플레이북 하나 → 실물로 검증. 이 절은 위 필독 계약과 최소 하드룰을 대체하지 않으며, 충돌하면 하드룰이 우선한다.

- 탐색·근거 수집·검증은 세션 안 서브에이전트에 맡긴다. 모델·effort는 `robin-mode/roles.md` 표를 따르고, 검증 모델은 고정한다.
- `runtug spawn` 워커는 독립적으로 머지 가능한 큰 단위(자기 PR·자기 Acceptance)만 띄운다. 리뷰 지적은 작성자가 직접 고치고 fix 워커를 띄우지 않는다.
- 머지: mergewake 리뷰 완료 + 필수 CI 초록 + critical/high 0 + 모든 medium/low에 처분이 있을 때 integrator가 head 고정으로 머지한다(`wake` 스킬의 머지 게이트).
- PR 본문·커밋에는 `Mergewake-Author-Family`, `Mergewake-Author-Profile`, `Mergewake-Task: <숫자 hk task id>` 트레일러를 단다. 숫자가 아닌 값은 알림 경로를 잃는다.

## 아키텍처

아키텍처의 분야별 기능 계약은 위의 필독 파일에 lossless-first로 분리되어 있다. 아래 최소 하드룰과 명시적 필독 목록은 어떤 진입점에서도 선택 사항이 아니다.

**Compatibility locator — analyze quick fast projection (ROB-1311):** complete contract text remains mandatory in `docs/agent-contracts/market-data-and-screener-contracts.md`. The root locator preserves the quick-only removed-field enumeration required by the static guard: `nxt_tradable`, `price_source`, `session_state`, `krx_prev_close`, `change_pct`, `venue`, `quote_asof`, `delayed`, `price_data_state`, `fresh_artifact_exists`. For a current quote, call `get_quote`.

**Compatibility locator — W5 retry algebra:** the complete mandatory contract text remains in `docs/agent-contracts/approval-and-shadow-contracts.md`. This root-retained, byte-identical source excerpt exists only for the root-only static consumer `tests/services/order_proposals/callback_inbox/test_retry_contract_surfaces.py::test_agents_md_states_the_worker_owned_rule`; it neither replaces nor reduces the required contract file.

**재시도 대수 (🔴 이걸 바꾸기 전에 런북 §5 를 읽을 것)**:
콜백 코어는 모든 예외를 `{"handled": False, "reason": "internal_error"}` 로 삼킨다.
그 문자열은 **브로커 leg 가 시작되지 않았다는 증거가 아니다** —
`revalidate_and_submit` 가 브로커에 닿은 뒤 commit 전에 던져진 예외도 같은 결과이고,
롤백은 nonce 를 **미소비** 상태로, published binding 을 **유효** 상태로 남긴다.
재시도하면 합법으로 보이면서 두 번 제출된다.

따라서 재실행 가능한 유일한 부류는 **코어에 진입하지 않았음이 증명된 실패**뿐:
- `retry_wait` ← **worker-owned pre-core phase 실패만**. 현재 명시적으로
  `PreCoreFailure` 를 만드는 경로는 코어 진입 전 notifier 해석 실패뿐이고,
  `schedule_retry` 가 조건부 UPDATE 로 DB 에서 `state='processing'` +
  `handler_entered_at`/`handler_completed_at`/`terminal_state_pending` 전부 NULL
  임을 재확인해야 기록된다. 🔴 **핸들러가 반환하는
  `mutation_not_started`/`retry`/`retryable`/`safe_to_retry` 는 진단용이며 재실행
  권한을 전혀 만들지 못한다**(`IGNORED_HANDLER_RETRY_KEYS`) — 이미 mutate 한
  핸들러도 똑같이 반환할 수 있기 때문이다. 코어 진입 마커 이후의 모든
  예외·결과·reason 은 terminal(succeeded/discarded/dead_letter)일 뿐 재시도 없음.
  저장 envelope 복원이 불가능하면 `discarded/envelope_invalid`, 현재 chat
  allowlist 에서 빠졌으면 `discarded/chat_revoked` 이며 둘 다 재시도하지 않는다
- `succeeded` ← `handled=True` (`results: ["unverified"]` 포함 — 모호한 *전송*은
  proposal/order 상태머신 소관이고, 콜백 재실행은 해결이 아니라 중복 위험)
- `discarded` ← 명시적 비즈니스 거부(nonce_replay/expired/guard_blocked/…), chat 취소,
  복원 불가 envelope
- `dead_letter` ← 코어 진입 후 `internal_error`·크래시·contract 위반, 또는 3회 소진.
  **자동 replay 없음. 권한 필드 스크럽됨. 운영자가 새 승인 카드를 발급해야 한다.**

내구 마커 3개가 프로세스가 죽은 뒤에도 이 판정을 가능하게 한다:
`handler_entered_at`(코어 호출 직전 단독 커밋 — "진입 전 사망"과 "진입 후 사망"의
유일한 내구 차이) / `handler_completed_at` + `terminal_state_pending`(코어 반환 직후
단독 커밋 — 마지막 커밋을 잃으면 recovery 가 **재실행이 아니라 스크럽 보수**를 한다).
🔴 세 마커는 **인과 순서**이고(완료⇒진입, 판정⇒진입+완료) DB CHECK
(`ck_..._handler_marker_order`)가 강제하며, **단조(monotonic)** 다 — 어떤 API 도
NULL 로 되돌리지 못한다. 재시도가 합법인 이유는 마커를 지웠기 때문이 아니라 CAS
술어가 애초에 NULL 이었음을 증명했기 때문이다. 또한 `processing` 행은
`started_at` 이 NOT NULL 이어야 한다(`ck_..._processing_started_at`) — NULL 이면
staleness 비교가 영원히 거짓이라 복구 스캔에서 보이지 않는다.

### 최소 하드룰 — 절대 위반 금지

1. **런타임 LLM 경계 (ROB-501)**: `app/**` 런타임 코드에 in-process LLM provider
   (Gemini/OpenAI/Grok 등) import·인스턴스화 금지. LLM 판단은 out-of-process MCP consumer 몫.
   정적 가드 테스트(`tests/services/action_report/snapshot_backed/test_no_internal_llm_imports.py`)가
   이를 스캔한다.
2. **브랜치 보호**: `main`·`production` 직접 push 금지. 모든 코드 변경은 hk task ID를 쓰는 branch + PR.
3. **Worktree 규칙**: canonical repo `/Users/mgh3326/work/auto_trader`는 항상 `main` 체크아웃 고정.
   코드 변경은 `/Users/mgh3326/work/auto_trader.<hk-id>` worktree에서 수행.
   머지된 브랜치 위에 계속 커밋 금지 — follow-up은 최신 `origin/main` 기준 새 브랜치로 시작.
4. **브로커 실행 표면은 전부 default-disabled**: demo/mock/live 실행 경로는 env 게이트
   (예: `BINANCE_SPOT_DEMO_ENABLED`, `KIWOOM_MOCK_ENABLED`, `TOSS_API_ENABLED`) +
   per-call `confirm=True` 이중 게이트 뒤에 있다. **게이트 완화, 호스트 allowlist 확장,
   fail-closed→fail-open 전환, 하드 인바리언트 상수(레버리지 1x, notional cap, 동시 포지션
   상한 등) 변경 금지.** 코드와 워커는 이것을 스스로 바꾸지 않는다. 바꿀 때의 절차는 다음과 같다.
   게이트 완화와 읽기 전용 시세 호스트 추가는 무엇을(게이트, 이전→이후, 이유) hk 에 적고, 그 결정을 이 규칙이나
   계약 문구에 적는 PR 로 적용한다(운영자 2026-11-26 `decision/2026-11-26/at-6667-live-orders-and-gates`,
   2026-11-29 `decision/2026-11-29/at-market-data-all-sources`). 상한 상수 인상, 종료일 연장,
   fail-closed→fail-open 전환은 운영자 결정이 먼저다.

   **누가 주문을 시작하나** (2026-11-30 기준. 줄마다 운영자 결정이 있다. 표에 없는 종류는 운영자에게 묻는다.)

   | 주문 종류 | 시작하는 쪽 | 근거 |
   |---|---|---|
   | 모의·데모·paper 주문, 그 러너와 예약 | auto_trader 설계 세션. 운영자에게 묻지 않는다 | `decision/2026-11-27/at-autonomous-strategy-orders` 8항, `decision/2026-11-26/at-6667-separate-approvals` 2항, `decision/2026-11-29/at-verification-writes-allowed`, `decision/2026-11-30/at-unattended-pilots` 5항 |
   | TradingView 알림 → 모의 주문(Binance 데모, Alpaca Paper) | 자동. 실계좌 경로로는 연결하지 않는다 | `decision/2026-11-30/at-unattended-pilots` 3항 |
   | 실전 pilot(아래 P2·P4·P5·P6 예외, 병합되면 P1) | 설계 세션: 게이트 설정, 실행 시작(`--confirm`, 예약 실행 포함), 정지. 운영자에게 묻지 않는다 | `decision/2026-11-30/at-design-session-runs-live-pilots` 1항 |
   | 새 실전 pilot: 기존 실계좌, 현금 또는 1배, 지정가만, 주문당 300,000 KRW 이하, 잠금 상수, 기본 off 게이트와 실행별 `--confirm`, kill, append-only 저널, 종료일 | 설계 세션이 결정 문서를 쓰고 시작한다. 그 PR 이 아래에 예외 문장을 더한다 | 같은 결정 2항 |
   | 전략 자동 실주문(Fillwire → E1 게이트웨이) | 승인 단위는 전략이다. 운영자가 전략 레지스트리 항목을 `live`로 승격하면(보드 승인 포함, hk 8221) Fillwire가 주문별 승인 없이 실행한다. KIS KRX 정규장은 기본 off `EXECUTION_INTENT_GATEWAY_KIS_LIVE_ENABLED`와 계좌 kill·계좌 지문·호출별 confirm이 필요하다. Toss 미국(hk 8463)은 기본 off `EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED`와 kill 행 `toss_live_us`·계좌 지문·confirm이 필요하고, 정규장 밖은 `EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_SESSIONS`(`pre`·`post`)가 있을 때만 Toss 달력 창 안에서 연다. Upbit live v3 레벨 플랜(hk 8500)은 `upbit` 시장 전략의 `live` 상태를 예약과 송신에서 확인하고 기본 off `EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED`, kill 행 `upbit_live`의 `ACTIVE`, 계좌 지문, 호출별 confirm이 필요하다. E1 NXT 신규 주문은 P2 공유 저널(`PilotJournal.claim`, origin `e1`)과 기존 P2 `PilotDispatch`로만 나가며 추가로 기본 off `EXECUTION_INTENT_GATEWAY_KIS_LIVE_NXT_ENABLED`와 `KIS_LIVE_P2_NXT_ENABLED`가 필요하다(hk 8288). E1 NXT 취소·정정은 hk 8458까지 송신 전에 거부한다 | `decision/2026-12-03/at-live-orders-by-approved-strategy`, `decision/2026-12-03/at-strategy-approval-on-board`, `decision/2026-12-03/at-live-pilot-caps-stage1`, `decision/2026-12-05/at-upbit-accumulate-by-strategy`. 운영자가 승격한 전략에 한해 `decision/2026-11-28/at-operator-list-recommended` 5항의 보류를 푼다 |
   | 실계좌 세션의 판단 주문 | 기존 제안·자동승인·승인 카드 경로 | `docs/agent-contracts/approval-and-shadow-contracts.md` |
   | 선물·신용·공매도·1배 초과 pilot(P3 포함), Upbit funding buy(hk 7378)의 매수 정책 작성과 시작, 계좌·키·입출금 | 운영자 | `decision/2026-11-30/at-design-session-runs-live-pilots` |

   이 표는 누가 시작하는지만 정한다. 각 경로의 게이트·상한·저널·미확정 주문 재송신 금지는 아래 문장과 계약 그대로다.
   아래 문장과 `docs/agent-contracts/broker-and-ledger-contracts.md` 의 pilot 절에 있는 "수동"·"수동 실행만"은 운영자 본인
   실행을 뜻하지 않는다.
   ROB-1474의 명시 운영자 결정(2026-11-02 mock-trading-all-venues-no-caps)은
   Alpaca paper 크기 상한 제거만 예외다. endpoint·예상 계정·이중 게이트는 유지한다.
   ROB-1474 전략 CLI도 기본 off 이중 게이트와 예상 계좌 검증을 유지하며,
   `mock_strategy_orders`의 sending/uncertain을 재전송하거나 journal을 지우지 않는다.
   `decision/2026-11-20/at-mock-uncertain-and-data-gaps` 항목 1 예외는 Alpaca paper의 해당 client_order_id 조회 HTTP 404에서만 미체결 sending/uncertain leg를 종결하고 잔량을 새 ID로 보낼 수 있게 한다.
   `decision/2026-11-21/at-binance-demo-not-found`는 같은 규칙을 `binance_spot_demo`에만 준다: 해당 client_order_id 조회가 응답 본문의 Binance 코드 -2013("order does not exist")이고 그 심볼의 완전한 `myTrades` 읽기에 이 주문으로 볼 수 있는 체결이 없을 때만 미체결 sending/uncertain leg를 `rejected`(0 fill)로 종결하고 잔량을 새 ID로 보낼 수 있다. 빈 본문·다른 코드·5xx·타임아웃·예외·잘린 `myTrades`·체결 발견은 상태와 예약을 유지하며, futures demo·Alpaca·live는 바뀌지 않는다.
   hk 4177의 명시 운영자 결정(2026-11-12, `decision/2026-11-12/at-b02-reconcile-and-3792`)은
   KIS live KR 주문 원장 대사의 무인 실행을 expiry/cancel 전이(terminal_only)로 한정해
   `KIS_LIVE_AUTO_RECONCILE_ENABLED` 하나로 허용하는 것만 예외다. fill booking(체결·저널·실현손익)은
   `KIS_LIVE_AUTO_RECONCILE_SAFETY_REVIEW_PASSED`를 포함한 두 플래그 게이트를 유지하며,
   브로커 주문·정정·취소 경로는 바뀌지 않는다.
   같은 결정 항목 2는 KIS US와 Toss 주문 원장의 무인 대사를 terminal_only로 한정해
   각각 `KIS_US_TERMINAL_AUTO_RECONCILE_ENABLED`와 `TOSS_TERMINAL_AUTO_RECONCILE_ENABLED`
   하나로 허용한다. 체결·저널·실현손익은 기존 게이트 뒤에 남는다.
   hk 5946의 명시 운영자 결정(2026-11-21, `decision-request/2026-11-21/at-futures-expansion` Q1–Q12 및 `decision-request/2026-11-21/at-futures-t3-values`)은 KIS 국내 선물 **모의(주간)** 주문의 place/cancel 경로만 예외로 허용한다 — 미니 KOSPI200 선물 한정, 지정가·1계약·동시 1포지션, 기본 off `KIS_FUTURES_MOCK_ENABLED`(정확히 `"true"`) AND 호출별 confirm 이중 게이트, 어떤 CLI·env 로도 올릴 수 없는 잠금 상수(계약 명목 50,000,000 KRW·일일 손실 한도 1,000,000 KRW·방향 인식 가드 0.02)다. 기존 상한과 기존 손실매도 가드는 바뀌지 않고, 옵션·야간 세션·실계좌·일반 KOSPI200 선물·자동 롤오버·스케줄러는 허용되지 않는다(실계좌는 새 결정이 필요하다).
   hk 5441의 명시 운영자 결정(2026-11-20, `decision/2026-11-20/at-5438-d1-d19` D3)은 의도 게이트웨이의 `upbit_live` v2 위임장 경로를 허용한다 — `EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED`(기본 false) AND 위임장 AND 계좌 kill 행 `ACTIVE` AND 호출별 confirm 헤더가 모두 필요하다. hk 8500의 v3 레벨 플랜 경로는 위 표의 승인된 전략이 권한이며 두 경로의 기존 게이트·`LOCKED_ENVELOPE`·손실매도 가드·쿨다운·loss_cut 상수는 바뀌지 않는다.
   hk 7373 운영자 결정(`decision/2026-11-29/at-live-pilots-approved`)은 KIS live P2의
   NXT 프리·애프터 지정가 pilot runner만 허용한다. `KIS_LIVE_P2_NXT_ENABLED="true"`와
   호출별 `--confirm`, 기존 승인 해시·send intent·손실매도 가드를 모두 적용한다.
   hk 7466 운영자 결정(`decision/2026-11-30/at-p2-symbols-and-cap`)에 따라 고정 종목은
   005930·000270·000660·005380·012450·035420·042700·068270·105560·373220, 주당
   1,500,000원이다. 실행 시점 `nxt_eligible` 검사에서 부적격 종목은 계속 거부한다.
   운영자 결정 `decision/2026-12-03/at-live-pilot-caps-stage1`(hk 8217)에 따라 주문 수량은
   floor(1,000,000원 / 지정가) 정수 주이고 주당 1,500,000원 이하이면 최소 1주다(000660도 매수 가능).
   KST 일 20주문·일 실현손실 200,000원·2026-12-31 종료를
   공유 append-only 저널로 통제한다. 비용 예약과 손실 투영은 체결 수량에 비례한다.
   매도 청산은 매수 체결이 입증한 수량 그대로이다.
   미확정 주문은 재송신하지 않고 새 주문을 막는다.
   hk 8213: 선택 `--level-plan-id <id>`는 `kr_nxt` 레벨 플랜에서 진입 종목만 고르고 매수 claim에 플랜 출처를 남기며, 활성·매수·미만료·고정 종목이 아니면 쓰기 전에 거부하고 가격·상한·게이트는 바꾸지 않는다.
   hk 7435의 Toss 경로(`--broker toss`)는 같은 pilot·같은 저널·같은 상한이며 추가로
   기본 off `KIS_LIVE_P2_NXT_TOSS_ENABLED="true"`가 필요하고 `nxt_pre`만 허용한다
   (Toss 통합 애프터마켓은 KRX·NXT 합집합이라 NXT 체결을 보장할 수 없다).
   hk 7393 P4 예외는 `decision/2026-11-29/at-live-pilots-approved` 및
   `decision/2026-11-29/at-live-pilot-p4-build-before-ready`에 따른 별도 Binance USD-M
   러너에 한정한다. 구현과 병합은 계정 준비 전에 가능하며, 실행은 USD-M 계정 및 키 권한·
   readiness 통과와 기본 off `BINANCE_USDM_LIVE_PILOT_ENABLED`(정확히 `"true"`) 및
   실행별 `--confirm`을 요구한다. 주문은 `fapi.binance.com`에만 보내며
   `api.binance.com`은 키 권한 조회와 hk 8924 체결 수집기의 서명 GET
   `/api/v3/account`·`/api/v3/myTrades`만 허용한다.
   P4 잠금 상수는 진입 목표 120 USDT(체결 확인 중단선 126 USDT)·UTC일 순손실 중단 100 USDT·잠금 최대 포지션 4(기본 실행 포지션 한도 2)이고 one-way·isolated·1x·LIMIT IOC·종료일은 그대로다(운영자 결정 `decision/2026-12-03/at-live-pilot-caps-stage1`, 이전 60/63/50 USDT·기본 1포지션에서 상향).
   hk 8926 P7은 운영자 결정 `decision/2026-12-14/at-binance-spot-manual-pilot`에 따른 Binance 현물 수동 주문과 fillwire 라인 청산만 허용하며 기본 off `BINANCE_SPOT_LIVE_PILOT_ENABLED`와 주문별 확인, 고정 상한·킬·추가 전용 저널을 요구한다.
   hk 7372의 명시 운영자 결정(2026-11-29, `decision/2026-11-29/at-live-pilots-approved`)은 Upbit P1 실행 품질 파일럿만 허용한다. `UPBIT_EXECUTION_PILOT_ENABLED`가 정확히 `true`이고 호출별 `--confirm`이 있어야 한다. KRW-BTC·KRW-ETH, 주문당 200,000 KRW, KST 하루 40건·실현손실 100,000 KRW, 총 노출 2,000,000 KRW, 종료일 2026-12-31 KST를 고정한다(운영자 결정 `decision/2026-12-03/at-live-pilot-caps-stage1`, 이전 50,000/40건/50,000/1,000,000 KRW에서 상향). 기존 실주문 가드에 계좌 지문, 킬 스위치, 추가 전용 선점 기록을 더한다. 송신 결과가 불명확하면 예약을 유지하고 재송신하지 않는다. 손실매도는 운영자 카드 경로로 남긴다.
   hk 8442: 선택 `run-once --level-plan-id <id>`는 `upbit` 라이브 레벨 플랜에서 진입 마켓(KRW-BTC·KRW-ETH만)을 고르고 매수 claim에 플랜 출처를 남기며, 최우선 매도호가가 플랜 매수 지정가 이하이면서 플랜 무효화가보다 위이고, 최우선 매수호가가 플랜 손절가보다 엄격히 위일 때만 새 진입을 보낸다. 활성·매수·라이브·미만료·고정 마켓이 아니면 새 진입만 쓰기 없이 거부하고(미해결 주문 복구·열린 매수 청산은 그대로 진행), 가격 방식·상한·게이트는 바꾸지 않는다.
   hk 7378의 명시 운영자 결정(`decision/2026-11-29/at-funding-buy-runner`)은 수동 Upbit funding buy CLI만 예외로 허용한다.
   `UPBIT_FUNDING_BUY_ENABLED` 정확히 `true` AND 실행별 `--confirm`, 계좌 지문, kill 파일,
   단일 송신 저널을 요구한다. 정책 예산 1,000,000 KRW 이하, KRW-USDT/BTC/ETH 지정가 매수만,
   시작 매도호가 × 1.005 이하, 마감 24시간 이하다. 목표 수량과 `mode`는 필수이며
   예산은 수수료를 포함한다. 기존 매수 검증과 손실매도 가드를 유지한다.
   hk 7392의 운영자 결정(`decision/2026-11-29/at-bithumb-pilot`)은 2026-12-31 KST까지 수동
   Bithumb P5만 허용한다. `BITHUMB_LIVE_PILOT_ENABLED`의 정확한 `"true"`와 호출별
   `--confirm`이 필요하며 주문당 10,000 KRW, KST 일일 20건·실현손실 10,000 KRW 상한을
   고정한다. `small-exec`은 일반 지정가 또는 `post_only` 지정가를 허용하며 매도는 보유 수량
   이내다. 라이브 프로브는 최우선 매수호가보다 5% 이상 낮은 `post_only` 지정가 매수만 허용하며,
   최초 계좌 검증과 ACK 및 주문 식별자가 일치하는 조회를 근거로 취소한다. 취소 전에
   체결되면 증거로 기록하고 동일 상한에 반영한다. 영속 claim 없이 송신하지 않으며 불명확한
   주문·취소는 조회만 한다.
   hk 7422의 운영자 결정(`decision/2026-11-30/at-p6-us-daymarket`)은 수동 KIS US 주간거래
   P6 러너(`scripts/kis_us_daymarket_pilot.py`)만 2026-12-31 KST까지 허용한다.
   `KIS_US_DAYMARKET_PILOT_ENABLED`의 정확한 `"true"`와 실행별 `--confirm`이 필요하다.
   운영자 결정 `decision/2026-11-30/at-p6-symbols-and-cap`에 따른 종목 NVDA·SPLG·QQQ·SMH·AMD·AAPL·MSFT·TSLA·META·AVGO에
   대해, 운영자 결정 `decision/2026-12-03/at-live-pilot-caps-stage1`(hk 8217)은 매수 지정가 수량을
   floor(1,500 USD / 지정가) 정수 주(주당 1,500 USD 이하이면 최소 1주), KST 일 20주문,
   수수료 포함 일 실현손실 200 USD로 잠금 상수를 정한다. Toss dayMarket 창과 KST 10:00–17:30의 교집합 안에서만 주문하고 미체결은
   창 종료 전 취소한다. 송신 전 append-only claim을 커밋하며 결과 불명 주문은 재송신하지 않는다.
   매도 청산은 진입 가격 상한보다 높은 지정가도 허용하되 기존 손실매도 가드를 그대로 통과한다.
   계좌가 이미 해당 종목을 보유해도 추가 매수 진입은 허용한다(보유 조회 실패는 계속 거부). 파일럿은
   자기 저널이 입증한 수량만 청산하고 계좌의 기존 보유분은 팔지 않으며, 진입가 아래로 팔지 않는 규칙과
   계좌 평단 기준 기존 손실매도 가드는 그대로 적용한다. 가드가 청산을 막으면 강행하지 않고
   `position_report`에 사유·청산가·계좌 평단·수량을 남긴다.
   실행은 요청 종목의 주문·포지션만 관리하고 다른 종목의 이월 포지션은 요청 종목의 진입 평가를
   막지 않는다(hk 7561, 종목당 포지션 하나, 열린 포지션마다 청산 슬롯과 비용을 예약, 다른 종목의
   미결 주문은 취소하지 않고 그 종목 실행에 넘긴다). 둘째 종목의 포지션은 기본 off
   `KIS_US_DAYMARKET_PILOT_MULTI_POSITION_ENABLED`가 필요하다. 진입을 막은 상한은
   `review.kis_us_daymarket_pilot_entry_blocks`와 출력에 남긴다.
   hk 8213: 선택 `--level-plan-id <id>`는 `us_day` 레벨 플랜에서 진입 종목만 고르고 매수 claim에 플랜 출처를 남기며, 활성·매수·미만료·고정 종목이 아니면 창 조회 전에 거부하고 플랜의 가격은 쓰지 않는다.
   기존 live 원장 writer·KIS live 호스트는 바뀌지 않는다.
5. **레저 쓰기는 서비스 레이어 경유만**: `alpaca_paper_order_ledger`,
   `binance_demo_order_ledger`, `kis_live_order_ledger`, `live_order_ledger`,
   `toss_live_order_ledger` 등 주문 레저에 직접 SQL INSERT/UPDATE/DELETE 금지.
   fill 기록은 evidence-first — 브로커 증거 없이 `filled` 마킹 금지.
   `execution_ledger` phantom 행은 삭제·수동 UPDATE 가 아니라
   `scripts/quarantine_execution_ledger_rows.py`(preview 기본·감사 기록)로만 격리하고,
   원장을 fill 로 읽는 새 리더는 `execution_ledger_in_effect()` 를 AND 한다 (#1175).
6. **스케줄러 등록 금지**: 신규 TaskIQ/cron/Prefect 스케줄 연결은 명시 승인 없이 금지.
   기본은 scheduleless 출고(CLI/수동 lever만).
   예외(운영자 2026-11-22, hk 6037): pi 자동 배포 follow 타이머의 유닛 파일(`deploy/shiftgate/pi/at-follow.*`)은 레포에 두되 설치·enable 은 운영자만 한다
   (`docs/agent-contracts/developer-reference-contracts.md` 「pi 자동 배포」). 레포 코드는 타이머를 스스로 설치하지 않는다.
   예외(운영자 2026-11-30, `decision/2026-11-30/at-design-session-runs-live-pilots`): 하드룰 4의 실전 pilot 러너를 시작하는
   Dagu 예약은 auto_trader 설계 세션이 등록·수정·삭제한다. 이 문장이 그 러너들에 대한 명시 승인이다. 레포 코드는 예약을
   스스로 설치하지 않는다. 모의 러너와 조건 감지기의 상시 예약(운영자 2026-11-26,
   `decision/2026-11-26/at-6667-separate-approvals` 2항)과 검증 목적의 DB 전용 예약(운영자 2026-11-29,
   `decision/2026-11-29/at-verification-writes-allowed`)도 설계 세션이 등록한다. 그 밖의 신규 스케줄은 위 규칙 그대로다.
7. **kis_mock 주문은 귀속 없이 나가지 않는다**: `place_order(is_mock=True)` /
   `account_mode="kis_mock"` 는 **`strategy` 필수**. 브로커 전송 **이전에**
   `review.kis_mock_signal_ledger` 에 신호 행이 커밋돼야 하고, 실패하면 주문을 보내지 않는다
   (`error_code`: `attribution_required` / `signal_record_unavailable`).
   **이 게이트를 우회·완화하거나 placeholder strategy 를 만들어 넣지 마라** — 귀속 불가는
   값이 아니라 에러다. 귀속을 못 정하겠으면 멈추고 운영자에게 보고하라.
   KR mock E3 설정 `KIS_MOCK_E3_ACTIVATION_ENABLED`는 기본 false다. 명시 opt-in과
   일치하는 모의 fingerprint만 §6 단일 운영자 동석·foreground 계약을 바인딩하며,
   기존 확인·귀속·킬·송신 가드와 스케줄러 금지는 그대로다.
8. **심볼 형식**: DB 기준은 `.` 구분(`BRK.B`). 변환은 `app/core/symbol.py`
   (`to_kis_symbol`/`to_yahoo_symbol`/`to_db_symbol`)만 사용하고 직접 문자열 치환 금지.
9. **검증·보고 규율**: 완료 주장 전 관련 테스트를 실제 실행하고 결과 원문을 보고하라.
   실패·스킵을 성공으로 보고 금지. push 완료 주장은 `git ls-remote`로 대조 가능해야 한다.
   플릿 세션에서 "관련 테스트"는 스폰 프리앰블의 `Host safety (fleet-v1)` 규칙이 정한 범위다 —
   변경한 범위의 테스트만 작업 worktree에서 로컬 실행하고, DB 통합 테스트와 전체 스위트는
   CI가 돌리므로 그 증거는 CI 결과다(로컬 DB 접속 금지).
10. **Secrets**: API 키·토큰 repo 커밋 금지. 로그·보고에 secret 값 출력 금지
   (missing env는 key 이름만 보고).
11. **Telegram 승인 콜백 durable inbox (W5)**: 게이트 3종
    (`ORDER_PROPOSALS_TELEGRAM_CALLBACK_DURABLE_ENABLED` / `..._WORKER_ENABLED` /
    `..._RECOVERY_SCHEDULE_ENABLED`) 전부 default false 유지. 콜백 코어의 게이트
    (published-binding preflight, 단일소비 nonce, commit lease, target lock,
    approval hash) 우회·이동 금지. **코어 진입 후의 generic `internal_error` 를
    재시도로 바꾸지 마라** — 브로커 미전송 증거가 아니라서 재주문이 된다
    (`docs/runbooks/telegram-callback-durable-inbox.md` §5). terminal 스크럽 DB
    CHECK 완화 금지. W5 TaskIQ envelope/result boundary는 job의 canonical UUID
    하나 또는 빈 recovery envelope만 허용하며, incoming retry/private labels와
    label metadata를 폐기하고 SmartRetry 권한을 주지 않는다. raw args/kwargs/
    labels/results/exception strings를 확장하거나 로그·Sentry·결과에 남기지 마라.
    `callback_query.from`은 exact built-in dict, `from.id`는 required exact
    bounded int, present `update_id`는 매번 exact bounded int여야 하며 coercion은
    금지한다. terminal 11-field scrub과 마지막 `update_identity_digest`를
    완화하지 마라.
12. **매수 게이트 A/B shadow (ROB-1301)**: variant B는 순수 기록이다.
    라이브 게이트 문언·주문·워치·제안 승격 금지. 채점 전 중간값으로 정책
    변경 금지. 스케줄러/자동화 트리거로 연결하지 마라. Q6 epoch의
    `collection_armed_at`/고정 28일 경계/policy projection hash는 변경 금지이며,
    `first_valid_record_at`으로 시작점을 옮기지 마라. 0건도
    `INSUFFICIENT_SAMPLE / NO_FIRING`으로 종료하고 readiness는 창 종료와 전 사건
    성숙의 AND다. caller wiring은 epoch marker serving 뒤 별도 PR에서만 한다.
13. **screener pick log**: `buy_candidate_fanout` 안에서 쓰지 마라 (no-write
    계약). 관측 레코더는 바깥, `SCREENER_PICK_LOG_ENABLED` 기본 false,
    fail-open, 스케줄러 금지. 가격은 exact decimal 문자열. #884부터
    `collection_version="funnel-a1"` 아래 A-record는 채택 여부와 무관하게
    고려된 소스 후보 전수를 기록하고(admission+reason 포함) 과거 행은
    소급 채우지 않는다.
14. **NHPLUG 모의 Stage 2 (#711)**: 데이터·주문은 moapi.nhplug.com:8443의 고정 경로만,
    계좌는 /n2/acctinfo의 acct_type=03 검증을 거친 같은 클라이언트의 모의 계좌만 사용한다.
    build 후 scheme·host·port·path·act_no·본문을 send 직전에 재검증하고 redirect·자동 재시도는 금지한다.
    운영 OAuth 호스트는 nhplug/auth.py의 token/revoke 2 path 예외뿐이다. 송신 게이트는 NHPLUG_MOCK_ENABLED(정확히 "true", 기본 false)
    하나이며(운영자 결정 `decision/2026-12-02/at-nh-mock-gates-simplified`로 KEY/TIME/DB/HOST/VENDOR 확인 플래그는 폐지, 설정해도 효과 없음) 꺼져 있으면 주문 의도와 송신을 막는다.
    지정가·KRX·비SOR 모의 주문만 허용하고 시장가·실계좌·vendor SDK·호스트 override·스케줄러 추가는 금지한다.
    같은 키는 기존 행만 반환하며, claim·fence 뒤 결과가 불명확하면 uncertain으로 남겨 날짜와 무관한 예약을 유지한다.
    성공·무주문 증명 코드 표는 기본 비어 있고, 번호만 있는 응답으로 accepted/rejected 하지 않는다.
    uncertain 해소와 T14 운영자 위험 인수는 docs/design/711-nhplug-dispatch-state-machine.md의 양성 증거와
    승인 행 조건을 따른다. 모의 주문 스모크는 운영자 또는 AT 설계 세션이 수행한다(운영자 결정 2026-11-29, `decision/2026-11-29/at-nh-mock-smoke-design-session`); 스폰된 워커는 주문하지 않는다.
    MCP 표면(#849)은 DEFAULT 프로필의 `nh_mock_*` 뿐이고 `NH_MOCK_MCP_ENABLED` 기본 false이며 호출별 `dry_run=False`와 `confirm=True`가 필요하다.
    operations 계층은 #711 dispatcher 호출 한 곳으로만 보내며, `order_type` 은 정확히 "limit" 외 전부
    네트워크 전에 거부하고, 정정·취소는 이 레저가 보내 번호가 결속된 주문만 허용한다. live 프로필·레인 등록 금지.
15. **Kiwoom ACCEPTANCE authority cessation (ROB-1340)**: confirmed BUY·cancel·reconcile은
    하나의 PostgreSQL coordination scope에서만 수행한다. cancel 직전 ownership 상실 시
    취소를 보내지 말고 cycle JSON live-order-risk를 먼저 append한 뒤 기존 Telegram
    notifier로 알린다. authority attempt/terminal DB 행은 append-only이며 current-cycle
    완전 열거 + exact committed receipt coverage + active-hold 0일 때만
    `RELEASE_VERIFIED`다. 빈 lock, pool close, PID 부재만으로 승격 금지.

16. **execution-ledger HTTP ingest (fillwire P0)**: `EXECUTION_LEDGER_INGEST_TOKEN`
    미설정 403 · 오류 401 을 유지하고 세션 쿠키가 이 토큰을 대체하게 만들지 마라.
    멱등키 `(broker, account_mode, venue, broker_order_id, fill_seq)` 를 약화하지 말고
    (`venue`/`account_mode` 제거 금지), 외부 ingest 행의 `source` 는 항상 `websocket`
    강제 · outer `source_run_id` 가 authority 다. 항목별 savepoint 를 전체 롤백으로
    바꾸지 마라. 원장 커밋이 권한자이며 다운스트림 실패로 커밋된 fill 을 되돌리지 마라.
    reconcile 트리거는 기존 커널만 호출하고 `dry_run` 기본 true · dry-run `backfilled=0`
    을 유지한다. `WS_LEDGER_SINK` 기본 `db` 유지, `http` 실패는 DB fail-open(유실 0),
    `WS_LEDGER_SINK_URL` 의 loopback/exact-path/no-userinfo 검증과
    `follow_redirects=False` 를 완화하지 마라. 마이그레이션·스케줄러 추가 금지.
    hk 4186 의 명시 운영자 결정(2026-11-12, decision/2026-11-12/at-operator-merge-rule16-q22)은 execution_ledger 에 filled_at_basis·fee_basis·tax_amount 를 더하는 추가형 마이그레이션과 writer 의 값 채우기만 예외로 허용한다. 멱등키·외부 ingest 행의 source=websocket 강제·항목별 savepoint·원장 커밋 권한·기존 재전송 갱신 동작은 바뀌지 않는다.
    hk 4734 의 명시 운영자 결정(2026-11-15, decision/2026-11-15/at-rule16-kiwoom-broker)은 execution_ledger 와 execution_ledger_reconcile_runs 의 broker CHECK 에 'kiwoom' 을 더하는 추가형 마이그레이션(NOT VALID 로 추가하고 후속 리비전이 VALIDATE)과 Kiwoom 모의 full 대사 부킹만 예외로 허용한다. Kiwoom 모의 full 대사는 execution_ledger 델타를 부킹하고, hk 4802 의 명시 운영자 결정(2026-11-15, `decision/2026-11-15/at-4802-kiwoom-journal`)에 따라 부킹한 각 델타를 같은 트랜잭션에서 `review.trades` 누적 upsert·`TradeJournal`(account `kiwoom_mock`)·공유 FIFO 청산·실현손익에 투영한다 — 미매칭 매도 잔여는 진척을 올리지 않고 수동 검토로 남긴다. 멱등키·외부 ingest 행의 source=websocket 강제·항목별 savepoint·원장 커밋 권한·기존 재전송 갱신 동작은 바뀌지 않는다.

17. **MCP 레인 계약**: `config/mcp_lane_allowlists/`의 `tool<TAB>basis`를 보존하고,
    등록 변경은 `tests/mcp_server/test_lane_allowlist_contract.py`와
    `test_profile_tool_snapshot.py`로 검증한다. D 제거·C niche 관측의 감사 범위와
    보존 예외는 `docs/runbooks/mcp-surface-cleanup-20260905.md`를 따른다.
    서버 진입점은 비었거나·없거나·공백뿐인 `MCP_PROFILE` 을 DEFAULT 로 폴백하지 않고
    기동을 거부한다(#1189). 모든 서버 정의는 프로필을 명시하며 이 폴백을 되살리지 마라.

18. **#789 DB 역할 전환 후 migration**: Stage 4 승인 뒤 분리된 프로덕션
    migration runner는 `SET ROLE at_migration_owner`로 DDL을 실행한다.
    새 객체를 앱이 사용하기 전 해당 migration에 객체별 `at_app` GRANT를 넣는다.
    개발·CI DB에 역할이 없을 수 있으므로 조건부 GRANT를 사용한다. Stage 4 전에는
    기존 migration 입력을 유지한다.
19. **기계식 손절 (ROB-1460)**: `LOT_EXIT_PLAN_WRITE_ENABLED`·
   `MECHANICAL_LOSS_CUT_SHADOW_ENABLED`·`MECHANICAL_LOSS_CUT_LIVE_ENABLED`·시장/계정
   allowlist 는 기본 off 유지. 스케줄 등록 금지. shadow 경로(`job`·`store`·`positions`·
   `rules`·`gate`·`plans`)는 브로커·주문 모듈을 import 하지 않는다. `loss_cut` 자동승인은
   이 제안에 묶인 결정 행과 스위치 AND 시장 AND 계정, `thresholds_confirmed` 뒤에서만
   풀리며, per-order·daily 캡을 올리거나 건너뛰지 마라. 평단 아래라는 이유만으로
   자르지 말고, 기록된 손절가 이탈·상승 중 제외·stale 가격 불발을 완화하지 마라.

20. **MCP dots 외부 접속 (hk 3592)**: DEFAULT MCP 는 기존 bearer `MCP_AUTH_TOKEN` 과 검증된
    Cloudflare Access assertion(`app/mcp_server/cf_access.py`) 두 자격증명만 받는다. 이메일 헤더 단독 신뢰,
    `MCP_CF_ACCESS_*` 부분 설정 허용, DEFAULT 아닌 프로필에서의 Access 활성화, Access 호출이 `x-paperclip-agent-id` 로
    다른 에이전트를 사칭하게 두는 것을 금지한다. 이 접속은 어떤 도구 게이트도 완화하지 않는다.
    상세·결정 근거는 `docs/agent-contracts/mcp-and-analysis-contracts.md` 의 "dots 외부 접속".

## 계약 찾아보기

이 표는 작업 위치를 찾는 보조 수단이다. 표의 행 하나만 읽어도 된다는 뜻이 아니며, 위의 모든 파일을 읽은 뒤에만 사용한다.

| 작업 분야 | 필독 계약 파일 | 포함된 기준 기능 절 |
|---|---|---|
| MCP·분석 | [MCP·분석 계약](docs/agent-contracts/mcp-and-analysis-contracts.md) | MCP 표면, LLM 경계, Hermes, 리포트·뉴스 계약 |
| 브로커·레저 | [브로커·레저 계약](docs/agent-contracts/broker-and-ledger-contracts.md) | Alpaca/Binance/KIS/Kiwoom/NHPLUG/토스, execution ledger |
| 시장 데이터·스크리너 | [시장 데이터·스크리너 계약](docs/agent-contracts/market-data-and-screener-contracts.md) | 시장 이벤트·리서치·스크리너·freshness |
| 승인·shadow | [승인·shadow 계약](docs/agent-contracts/approval-and-shadow-contracts.md) | Telegram durable inbox, buy gate A/B |
| 데이터 모델·심볼 | [데이터 모델·심볼 계약](docs/agent-contracts/data-model-and-symbol-contracts.md) | DB 구조, 심볼, API 클라이언트, 정책 YAML |
| 개발 참고 | [개발 참고 계약](docs/agent-contracts/developer-reference-contracts.md) | 환경, 테스트, 문제 해결, 참고 문서 |

## 유지 규약

새 기능은 관련 분야 계약에 같은 PR에서 추가한다. 새 안전 경계·계약이 생기면 이 파일의 최소 하드룰과 명시적 필독 목록도 필요 시 같은 PR에서 함께 갱신한다. 이 구조는 총 필독 토큰 감소를 주장하지 않는다.

## 브랜치 & PR 워크플로우

### 브랜치 보호
- **main**, **production** 브랜치는 보호됨 — 직접 push 금지
- 모든 코드 변경은 Pull Request를 통해 머지

### 브랜치 역할
- **main**: 개발 브랜치 (모든 PR의 base)
- **production**: 배포 브랜치 (GHCR 이미지 빌드 트리거)

### 브랜치 네이밍
```
hk-<id>-<slug>               # 새 작업 브랜치 (예: hk-2787-agents-hk-ids)
wk/<slug>                    # 스폰된 워커 브랜치
PR 제목: hk <id>: <설명>
커밋 제목: hk-<id>: <설명>
PR 본문 trailer: Mergewake-Task: <id>
```

기존 `ROB-…` ID는 과거 참조로 유지하며 새 작업 ID로 사용하지 않습니다.

### 워크플로우
1. `main` 브랜치에서 hk 작업용 branch 생성
2. 코드 변경 후 커밋
3. `hk <id>: <설명>` 형식으로 PR 생성 (base: `main`)
4. 리뷰 후 머지
5. 배포 시 `main` → `production` 머지

### Worktree 운영 규칙 (필수)

**canonical repo `/Users/mgh3326/work/auto_trader` 는 항상 `main` 체크아웃 고정. 배포 머지 시에만 `production` 으로 일시 전환.** canonical repo에서 feature/fix 브랜치를 체크아웃하거나 작업하지 않습니다.

코드 변경은 worktree에서 수행합니다. 다만 **새 hk 작업/병렬 작업**과 **같은 hk 작업의 follow-up**을 구분합니다:

- 새 hk 작업, 병렬 작업, 기존 worktree가 dirty인 경우, 또는 이전 diff/reference를 보존해야 하는 경우: 새 worktree를 만듭니다.
- 같은 hk 작업의 follow-up이고 기존 worktree가 clean하며 재사용 가능하면: 기존 worktree를 재사용해도 됩니다. 물리 worktree를 매번 새로 만드는 것이 필수는 아닙니다.
- PR이 merge된 브랜치 위에서 계속 커밋하지 않습니다. follow-up 작업은 항상 최신 `origin/main` 기준 새 branch로 시작합니다.
- worktree 재사용 전에는 `git status --short`, 필요한 diff/reference 백업, `git fetch --prune`을 먼저 확인합니다.

```bash
# canonical repo 업데이트
cd /Users/mgh3326/work/auto_trader
git fetch --prune origin
git switch main
git pull --ff-only

# 새 hk 작업/병렬 작업: 새 worktree 생성
git worktree add ../auto_trader.<hk-id> -b hk-<id>-<slug> origin/main

# 같은 hk 작업 follow-up: 기존 worktree가 clean하면 재사용
cd /Users/mgh3326/work/auto_trader.<hk-id>
git status --short
git fetch --prune origin
git switch -c <new-followup-branch> origin/main

# PR 머지 후 정리 (필요 diff/reference가 없고 clean한 상태에서)
cd /Users/mgh3326/work/auto_trader
git worktree remove ../auto_trader.<hk-id>
git branch -D <branch-name>
```

- **표준 worktree 경로**: `/Users/mgh3326/work/auto_trader.<hk-id>` (예: `/Users/mgh3326/work/auto_trader.hk-2787-agents-hk-ids`)
- 이전 경로 `.claude/worktrees/`, `~/.claude/worktrees/`, `~/auto_trader/.worktrees/` 는 deprecated — 남아 있다면 표준 경로로 이관하거나 prune
- 이관: `git worktree move <old-path> <new-path>` (dirty 없는 상태에서)
- 삭제된 원격 브랜치(`upstream gone`) 는 주기적으로 `git fetch --prune && git branch -vv | grep ': gone\]'` 로 확인하고 정리

### CI — 3단계(T-PR / T-POST / T-DEPLOY)와 PR 게이트 (ROB-1294, ROB-1454, hk 2939)

PR 은 자기가 바꾼 것만 검사받고 `lint` + `PR gate` 로 머지된다. 전체 스위트
(`lint` · `taskiq-smoke` · `test (3.13, 1..4)`)는 main push·`workflow_dispatch` 와
분류기가 `run_all` 이라고 한 PR 에서만 돈다. 머지는 배포가 아니므로 `blocking` 경로도
예외 없이 같고, 그 목록은 리뷰 2회·자동 revert 없음을 뜻한다.

- **T-PR** (`pull_request`): `lint` · `change-classifier` · `affected-tests` · `PR gate`.
  `security` 는 T-POST 전용이고, `frontend` 는 분류기 `lanes` 에
  `frontend` 가 있는 PR 에서만 돈다.
- **T-POST** (main/develop push, `workflow_dispatch`): 전체 스위트 + `security` · `frontend`.
  main push 는 같은 ref 의 이전 push 실행을 취소한다(최신 head 만 돈다). `workflow_dispatch`
  는 `github.run_id` 가 든 자기 group 이라 push 에 취소되지 않는다. PR 동작은 그대로다.
- **T-DEPLOY**: `scripts/deploy_ci_gate.py` 가 그 SHA 의 전체 스위트 초록을 강제한다.
- **취소 규칙**: push/dispatch 에서 필수 child 중 통과하지 못한 것이 전부 `cancelled` 이면
  (failure·missing·미인가 skip 없음) `gate-verdict` 가 `superseded` 로 끝나고 `PR gate` 는
  **skipped** 가 된다 — mergewake 는 unknown 으로 보고 hold 한다. 🔴 `pull_request` 에서는
  적용하지 않는다: `cancelled` 는 그대로 red 다(skipped 필수 체크는 GitHub 에서 초록 병합 버튼).
  취소된 `Test` run 에 대해서는 `deploy.yml` 의 자동 이미지 빌드도 skipped 다(run 결론을 본다).
  exact-SHA 게이트는 run 결론이 아니라 전체 스위트 job 6개의 결론을 본다 — 취소 전에 6개가
  모두 초록이면 그 SHA 는 통과한다. 6개 중 하나라도 취소됐으면 먼저
  `gh workflow run test.yml --ref <ref>` 로 그 SHA 의 전체 스위트를 돌려야 한다(bare SHA 는
  임시 브랜치를 그 SHA 에 만들어 dispatch).
- **러너 선택**: push/dispatch 에서 도는 모든 job 의 `runs-on` 은
  `vars.AUTO_TRADER_POST_LINUX_RUNNER` 를 읽고 없으면 `ubuntu-latest` 다. 🔴 public 레포이므로
  `pull_request` 에서 닿는 job 은 변수값이나 `self-hosted` 라벨로 풀리면 안 된다
  (`github.event_name != 'pull_request'` 가드). 🔴 이 가드는 라우팅 기본값이지 보안 경계가
  아니다 — `pull_request` 실행은 PR head 의 워크플로우 파일을 읽으므로 PR 이 가드를 지울 수
  있다. 경계는 워크플로우 밖(외부 기여자 실행 승인, 러너가 이 레포의 PR 실행을 받지 않는 설정)
  에서 강제하고, 그것을 확인하기 전에는 변수를 설정하지 않는다(런북 §0 Runner selection).
  변수는 desk 가 설정하고, `services:`
  (Postgres, Redis) 를 쓰는 job 이 있어 Linux self-hosted 러너에는 Docker 가 필요하다.
  macOS job 은 없다.

- **분류기**: `scripts/ci/classify_changes.py` — 변경 경로 → lane·실행할 테스트 파일 (stdlib only)
- **게이트**: `scripts/ci/aggregate_required.py --pr-gate` — 분류기 출력으로만 skip 을 인가
- **워크플로우 job**: `.github/workflows/test.yml` 의 `change-classifier` · `affected-tests` · `gate-verdict` · `pr-gate`
- **계약 테스트**: `tests/ci/`
- **런북**: `docs/runbooks/ci-required-aggregator.md`

**fail-closed 규칙**: 분류기는 unknown path·rename/copy/delete·공유 CI/config/test 인프라·
빈 change set·base SHA 부재·테스트를 하나도 고르지 못한 경로·500 파일 초과 선택을 전부
`run_all=true` 로 떨어뜨리고, 지정된 SHA 해석 실패·git 실패·malformed diff 는 성공으로
세탁하지 않고 **job 을 red** 로 만든다. 게이트는 child 의 `failure`/`cancelled`(PR)/미인가
`skipped`/결과 부재/미지의 결과 문자열을 전부 red 로 본다. 🔴 full-suite job 의 `if:` 를
main 에서 skip 될 수 있게 바꾸지 마라(`tests/ci/test_pr_gate_workflow_contract.py`).

🔴 **배포는 그 SHA 에서 전체 스위트가 초록이어야 한다** —
`scripts/deploy_ci_gate.py`가 pi 전진 배포(`deploy/shiftgate/pi/deploy.sh`)와 이미지 게시 전에 강제한다
(`docs/runbooks/pi-shiftgate-deploy.md` §8 Exact-SHA full-suite gate).
PR 의 `PR gate` 초록은 이 증거가 아니며, branch protection 편집은 운영자 전용이다.

## 주요 워크플로우

플릿 세션(스폰된 워커, 디자인 세션, 리드 세션)은 테스트·DB·호스트 규칙에 스폰 프리앰블의 `Host safety (fleet-v1)` 블록을 따른다. 아래 명령은 사람과 CI를 위한 것이다.

### 1. 데이터베이스 모델 변경

```bash
# 1. app/models/에서 모델 수정
# 2. 마이그레이션 자동 생성
uv run alembic revision --autogenerate -m "description"

# 3. 생성된 마이그레이션 파일 검토 (alembic/versions/)
# 4. 적용
uv run alembic upgrade head

# 5. 문제 시 롤백
uv run alembic downgrade -1
```

**중요:** Alembic은 async 엔진 사용 - `alembic/env.py` 참고

**#789 DB 역할 전환 후 프로덕션 마이그레이션 계약:** Stage 4가 승인되어
마이그레이션 DSN이 분리된 배포에서는 전용 runner가
`AT_MIGRATION_SET_ROLE=at_migration_owner`로 시작해야 한다. 새 객체의 소유자는
`at_migration_owner`이며, 기본 권한은 새 테이블·시퀀스·함수의 앱 권한을 주지 않는다.
앱이 새 객체를 사용하기 전에 해당 migration에 객체별 `at_app` GRANT를 검토해 넣어라.
개발·CI DB에 `at_app`이 없을 수 있으므로 role 존재 여부를 확인한 조건부 GRANT를
사용한다. Stage 4 승인 전에는 기존 migration 입력과 실행 경로를 유지한다.
