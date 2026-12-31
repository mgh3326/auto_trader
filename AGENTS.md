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

작업을 시작하기 전에 이 파일 전체를 읽고, 작업이 닿는 분야의 계약 절을 읽어라. 계약 파일은 자동으로 로드되지 않는다
(합계 90만 자가 넘는다). 분야별 파일은 아래 「계약 찾아보기」 표에 있다.

1. 분야 파일의 절 목록을 본다: `grep -nE '^#{2,3} ' docs/agent-contracts/<파일>.md`
2. 바꾸거나 호출할 모듈·테이블·도구·env 이름으로 전체를 찾는다: `grep -rn '<이름>' docs/agent-contracts/`
3. 1·2에서 걸린 절은 처음부터 끝까지 읽는다. 검색에 걸린 줄만 읽고 판단하지 마라. 그 절이 가리키는 다른 절도 읽는다.

- 주문·취소·정정, 레저 쓰기, 실행 게이트·상한, 승인 경로에 닿으면 브로커·레저 계약과 승인·shadow 계약 **양쪽**에서 위 절차를 밟는다.
- 여러 분야에 걸치면 분야마다 한다. 어느 분야인지 모르면 여섯 파일 모두의 절 목록을 본다.
- 관련 절을 찾지 못했으면 계약이 없다고 단정하지 말고, 찾은 방법을 보고에 적는다.

해당 분야의 계약 파일이 없거나 읽을 수 없으면 작업을 중단하라. 문서 속 예시 명령은 실행 승인이나 운영 권한을 부여하지 않는다.
계약 파일을 이 파일에 import(`@` 경로)로 다시 넣지 마라. 모든 세션의 컨텍스트에 전문이 들어간다.

## 작업 방식 (robin-mode)

비자명한 작업은 rstack의 `robin-mode` 스킬로 한다: 목표 재진술 → 데이터 형태 → 닫힌 Acceptance 목록 → 플레이북 하나 → 실물로 검증. 이 절은 위 필독 계약과 최소 하드룰을 대체하지 않으며, 충돌하면 하드룰이 우선한다.

- 서브에이전트는 여러 파일을 넓게 훑는 조사처럼 독립적이고 큰 일에만 쓴다. 몇 번의 도구 호출로 끝나는 탐색과 검증은 본 세션이 직접 하고, 맡긴 일은 다시 하지 않는다. 쓸 때는 모델·effort를 `robin-mode/roles.md` 표에 따르고, 검증 모델은 고정한다.
- `runtug spawn` 워커는 독립적으로 머지 가능한 큰 단위(자기 PR·자기 Acceptance)만 띄운다. 리뷰 지적은 작성자가 직접 고치고 fix 워커를 띄우지 않는다.
- 머지: mergewake 리뷰 완료 + 필수 CI 초록 + critical/high 0 + 모든 medium/low에 처분이 있을 때 integrator가 head 고정으로 머지한다(`wake` 스킬의 머지 게이트).
- PR 본문·커밋에는 `Mergewake-Author-Family`, `Mergewake-Author-Profile`, `Mergewake-Task: <숫자 hk task id>` 트레일러를 단다. 숫자가 아닌 값은 알림 경로를 잃는다.

## 아키텍처

분야별 기능 계약은 `docs/agent-contracts/` 에 있다. 아래 최소 하드룰과 위 필독 절차는 어떤 진입점에서도 선택 사항이 아니다.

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
   2026-11-29 `decision/2026-11-29/at-market-data-all-sources`). 실전 파일럿 잠금 상한 인상과 종료일 연장은 R6의 운영자 결정 사항이다.
   fail-closed→fail-open 전환 예외에는 운영자 결정이 먼저 필요하다.

   **누가 주문을 시작하나** (표에 없는 새 실주문 종류는 R6을 따른다.)

   | 주문 종류 | 시작하는 쪽 | 근거 |
   |---|---|---|
   | 모의·데모·paper 주문, 그 러너와 예약 | auto_trader 설계 세션. 운영자에게 묻지 않는다 | `decision/2026-11-27/at-autonomous-strategy-orders` 8항, `decision/2026-11-26/at-6667-separate-approvals` 2항, `decision/2026-11-29/at-verification-writes-allowed`, `decision/2026-11-30/at-unattended-pilots` 5항 |
   | TradingView 알림 → 모의 주문(Binance 데모, Alpaca Paper) | 자동. 실계좌 경로로는 연결하지 않는다 | `decision/2026-11-30/at-unattended-pilots` 3항 |
   | 기존 실전 pilot(P1·P2·P4·P5·P6) | 설계 세션: 게이트 설정, 실행 시작(`--confirm`, 예약 실행 포함), 정지. 운영자에게 묻지 않는다 | `decision/2026-11-30/at-design-session-runs-live-pilots` 1항 |
   | 새 실전 pilot: 기존 실계좌, 현금 또는 1배, 지정가만, 주문당 300,000 KRW 이하, 잠금 상수, 기본 off 게이트와 실행별 `--confirm`, kill, append-only 저널, 종료일 | 설계 세션이 결정 문서를 쓰고 시작한다. 그 PR에서 브로커·레저 계약에 예외를 기록한다. 표에 없는 새 실주문 종류는 R6을 따른다 | 같은 결정 2항 |
   | 전략 자동 실주문(Fillwire → E1 게이트웨이) | 승인 단위는 전략이다. 운영자가 전략 레지스트리 항목을 `live`로 승격하면(보드 승인 포함, hk 8221) Fillwire가 주문별 승인 없이 실행한다. KIS KRX 정규장은 기본 off `EXECUTION_INTENT_GATEWAY_KIS_LIVE_ENABLED`와 계좌 kill·계좌 지문·호출별 confirm이 필요하다. Toss 미국(hk 8463)은 기본 off `EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED`와 kill 행 `toss_live_us`·계좌 지문·confirm이 필요하고, 정규장 밖은 `EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_SESSIONS`(`pre`·`post`)가 있을 때만 Toss 달력 창 안에서 연다. Upbit live v3 레벨 플랜(hk 8500)은 `upbit` 시장 전략의 `live` 상태를 예약과 송신에서 확인하고 기본 off `EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED`, kill 행 `upbit_live`의 `ACTIVE`, 계좌 지문, 호출별 confirm이 필요하다. E1 NXT 신규 주문은 P2 공유 저널(`PilotJournal.claim`, origin `e1`)과 기존 P2 `PilotDispatch`로만 나가며 추가로 기본 off `EXECUTION_INTENT_GATEWAY_KIS_LIVE_NXT_ENABLED`와 `KIS_LIVE_P2_NXT_ENABLED`가 필요하다(hk 8288). E1 NXT 취소·정정은 hk 8458까지 송신 전에 거부한다 | `decision/2026-12-03/at-live-orders-by-approved-strategy`, `decision/2026-12-03/at-strategy-approval-on-board`, `decision/2026-12-03/at-live-pilot-caps-stage1`, `decision/2026-12-05/at-upbit-accumulate-by-strategy`. 운영자가 승격한 전략에 한해 `decision/2026-11-28/at-operator-list-recommended` 5항의 보류를 푼다 |
   | 실계좌 세션의 판단 주문 | 기존 제안·자동승인·승인 카드 경로 | `docs/agent-contracts/approval-and-shadow-contracts.md` |
   | Upbit funding buy(hk 7378) | 운영자가 매수 정책을 작성하고 각 실전 실행을 `--confirm`으로 시작한다. 설계 세션은 구현·검증·명령 준비를 맡는다 | `decision/2026-11-29/at-funding-buy-runner` |
   | 표에 없는 새 실주문 종류(선물·신용·공매도·1배 초과 pilot 포함) | 운영자 | `decision/2026-12-14/at-hardrule-cleanup` |

   파일럿별 예외·게이트·상한·저널·재송신 규칙은 [브로커·레저 계약](docs/agent-contracts/broker-and-ledger-contracts.md)에 있다.
   hk 8926 P7은 운영자 결정 `decision/2026-12-14/at-binance-spot-manual-pilot`을 따르는 읽기·저널 코어만 제공하며 실주문 경로는 없고, 추후 hk 8927·8929가 기본 off `BINANCE_SPOT_LIVE_PILOT_ENABLED`, 주문별 확인과 기존 고정 상한·킬·추가 전용 저널을 갖춰야 한다.

5. **레저 쓰기는 서비스 레이어 경유만**: `alpaca_paper_order_ledger`,
   `binance_demo_order_ledger`, `kis_live_order_ledger`, `live_order_ledger`,
   `toss_live_order_ledger` 등 주문 레저에 직접 SQL INSERT/UPDATE/DELETE 금지.
   fill 기록은 evidence-first — 브로커 증거 없이 `filled` 마킹 금지.
   `execution_ledger` phantom 행은 삭제·수동 UPDATE 가 아니라
   `scripts/quarantine_execution_ledger_rows.py`(preview 기본·감사 기록)로만 격리하고,
   원장을 fill 로 읽는 새 리더는 `execution_ledger_in_effect()` 를 AND 한다 (#1175).
6. **운영 권한과 예약**: 설계 세션은 운영자 승인 없이 예약(Dagu·TaskIQ·cron·Prefect 등)을 등록·수정·삭제하고,
   마이그레이션·배포·비밀값이 아닌 env 설정·모의/paper/읽기 전용 게이트 활성화·데이터 보관 및 정리·기존 실전 파일럿 운영을 한다.
   새 종류의 실주문을 시작하는 예약에는 해당 주문 종류의 운영자 결정이 필요하다. 레포 코드는 운영 예약을 직접 설치하지 않는다.
   개별 기능의 실행 조건과 배포 검증은 해당 계약을 따른다.

   운영자 전용 범위는 돈 이동·출금·입금, 비밀값 직접 취급, 새 외부 계정·키 발급,
   표에 없는 새 실주문 종류(선물·신용·공매도·1배 초과 포함), 실전 파일럿 잠금 상한 인상과 종료일 연장이다.
   근거 `decision/2026-12-14/at-hardrule-cleanup` 항목 4.

7. **kis_mock 주문은 귀속 없이 나가지 않는다**: `place_order(is_mock=True)` /
   `account_mode="kis_mock"` 는 **`strategy` 필수**. 브로커 전송 **이전에**
   `review.kis_mock_signal_ledger` 에 신호 행이 커밋돼야 하고, 실패하면 주문을 보내지 않는다
   (`error_code`: `attribution_required` / `signal_record_unavailable`).
   **이 게이트를 우회·완화하거나 placeholder strategy 를 만들어 넣지 마라** — 귀속 불가는
   값이 아니라 에러다. 귀속을 못 정하겠으면 주문을 멈추고 설계 세션에 보고하라.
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
11. **Telegram 승인 콜백 durable inbox (W5)**: 세 게이트는 기본 off다. 승인·재시도·스크럽 경계를 우회하지 마라. [승인·shadow 계약](docs/agent-contracts/approval-and-shadow-contracts.md#telegram-승인-콜백-durable-inbox-w5)을 따른다.
12. **R12 — 2026-12-14 하드룰에서 은퇴**. 매수 게이트 A/B shadow는 [승인·shadow 계약](docs/agent-contracts/approval-and-shadow-contracts.md#매수-게이트-ab-shadow-rob-1301)을 따른다.
13. **screener pick log**: 기록 게이트는 기본 off다. 후보 fanout의 no-write 경계를 우회하지 마라. [시장 데이터·스크리너 계약](docs/agent-contracts/market-data-and-screener-contracts.md#screener-pick-log-prospective-bakeoff)을 따른다.
14. **NHPLUG 모의 Stage 2 (#711)**: 모의 송신·MCP 게이트는 기본 off다. 모의 계좌·고정 엔드포인트·송신 검증을 우회하지 마라. [브로커·레저 계약](docs/agent-contracts/broker-and-ledger-contracts.md#nhplug-mock-dispatch-state-machine-stage-2)을 따른다.
15. **R15 — 2026-12-14 하드룰에서 은퇴**. Kiwoom ACCEPTANCE는 [브로커·레저 계약](docs/agent-contracts/broker-and-ledger-contracts.md#kiwoom-mock-account-lifecycle-rob-97--rob-319)을 따른다.

16. **execution-ledger HTTP ingest (fillwire P0)**: `EXECUTION_LEDGER_INGEST_TOKEN`
    미설정 403 · 오류 401 을 유지하고 세션 쿠키가 이 토큰을 대체하게 만들지 마라.
    멱등키 `(broker, account_mode, venue, broker_order_id, fill_seq)` 를 약화하지 말고
    (`venue`/`account_mode` 제거 금지). 현재 토큰 ingest는 수락한 행의 `source` 를 `websocket` 으로 기록하며
    `fillwire_rest` 입력을 거부한다. hk 8943 F0의 스키마·라우터가 배포된 뒤에는 fillwire의 REST 복구 체결도
    받아 출처를 `websocket` 또는 `fillwire_rest` 로 기록한다(`decision/2026-12-14/at-hardrule-cleanup`).
    F0의 마이그레이션 예외는 `execution_ledger.source` CHECK에 `fillwire_rest` 를 추가하는 범위다.
    outer `source_run_id` 가 authority 다.
    항목별 savepoint 를 전체 롤백으로 바꾸지 마라. 원장 커밋이 권한자이며 다운스트림 실패로 커밋된 fill 을 되돌리지 마라.
    reconcile 트리거는 기존 커널만 호출하고 `dry_run` 기본 true · dry-run `backfilled=0`
    을 유지한다. `WS_LEDGER_SINK` 기본 `db` 유지, `http` 실패는 DB fail-open(유실 0),
    `WS_LEDGER_SINK_URL` 의 loopback/exact-path/no-userinfo 검증과
    `follow_redirects=False` 를 완화하지 마라. 마이그레이션·스케줄러 추가 금지.
    hk 4186 의 명시 운영자 결정(2026-11-12, decision/2026-11-12/at-operator-merge-rule16-q22)은 execution_ledger 에 filled_at_basis·fee_basis·tax_amount 를 더하는 추가형 마이그레이션과 writer 의 값 채우기만 예외로 허용한다. 멱등키·항목별 savepoint·원장 커밋 권한·기존 재전송 갱신 동작은 바뀌지 않는다.
    hk 4734 의 명시 운영자 결정(2026-11-15, decision/2026-11-15/at-rule16-kiwoom-broker)은 execution_ledger 와 execution_ledger_reconcile_runs 의 broker CHECK 에 'kiwoom' 을 더하는 추가형 마이그레이션(NOT VALID 로 추가하고 후속 리비전이 VALIDATE)과 Kiwoom 모의 full 대사 부킹만 예외로 허용한다. Kiwoom 모의 full 대사는 execution_ledger 델타를 부킹하고, hk 4802 의 명시 운영자 결정(2026-11-15, `decision/2026-11-15/at-4802-kiwoom-journal`)에 따라 부킹한 각 델타를 같은 트랜잭션에서 `review.trades` 누적 upsert·`TradeJournal`(account `kiwoom_mock`)·공유 FIFO 청산·실현손익에 투영한다 — 미매칭 매도 잔여는 진척을 올리지 않고 수동 검토로 남긴다. 멱등키·항목별 savepoint·원장 커밋 권한·기존 재전송 갱신 동작은 바뀌지 않는다.

17. **MCP 레인 계약**: `config/mcp_lane_allowlists/`의 `tool<TAB>basis`를 보존하고,
    등록 변경은 `tests/mcp_server/test_lane_allowlist_contract.py`와
    `test_profile_tool_snapshot.py`로 검증한다. D 제거·C niche 관측의 감사 범위와
    보존 예외는 `docs/runbooks/mcp-surface-cleanup-20260905.md`를 따른다.
    서버 진입점은 비었거나·없거나·공백뿐인 `MCP_PROFILE` 을 DEFAULT 로 폴백하지 않고
    기동을 거부한다(#1189). 모든 서버 정의는 프로필을 명시하며 이 폴백을 되살리지 마라.

18. **#789 DB 역할 전환 후 migration**: Stage 4 전에는 기존 입력을 유지하고, 전환 후에는 전용 역할과 객체별 조건부 GRANT를 우회하지 마라. [개발 참고 계약](docs/agent-contracts/developer-reference-contracts.md#789-프로덕션-마이그레이션-역할)을 따른다.
19. **기계식 손절 (ROB-1460)**: 쓰기·shadow·live 게이트와 시장/계정 allowlist는 기본 off다. 승인·상한·가격 가드를 우회하지 마라. [브로커·레저 계약](docs/agent-contracts/broker-and-ledger-contracts.md#기계식-손절과-lot-exit-plan-rob-1460)을 따른다.

20. **MCP dots 외부 접속 (hk 3592)**: DEFAULT MCP 는 기존 bearer `MCP_AUTH_TOKEN` 과 검증된
    Cloudflare Access assertion(`app/mcp_server/cf_access.py`) 두 자격증명만 받는다. 이메일 헤더 단독 신뢰,
    `MCP_CF_ACCESS_*` 부분 설정 허용, DEFAULT 아닌 프로필에서의 Access 활성화, Access 호출이 `x-paperclip-agent-id` 로
    다른 에이전트를 사칭하게 두는 것을 금지한다. 이 접속은 어떤 도구 게이트도 완화하지 않는다.
    상세·결정 근거는 `docs/agent-contracts/mcp-and-analysis-contracts.md` 의 "dots 외부 접속".

## 계약 찾아보기

작업이 닿는 행의 파일에서 위 「작업 시작 전 필독 계약」 절차로 관련 절을 읽는다.

| 작업 분야 | 필독 계약 파일 | 포함된 기준 기능 절 |
|---|---|---|
| MCP·분석 | [MCP·분석 계약](docs/agent-contracts/mcp-and-analysis-contracts.md) | MCP 표면, LLM 경계, Hermes, 리포트·뉴스 계약 |
| 브로커·레저 | [브로커·레저 계약](docs/agent-contracts/broker-and-ledger-contracts.md) | Alpaca/Binance/KIS/Kiwoom/NHPLUG/토스, execution ledger |
| 시장 데이터·스크리너 | [시장 데이터·스크리너 계약](docs/agent-contracts/market-data-and-screener-contracts.md) | 시장 이벤트·리서치·스크리너·freshness |
| 승인·shadow | [승인·shadow 계약](docs/agent-contracts/approval-and-shadow-contracts.md) | Telegram durable inbox, buy gate A/B |
| 데이터 모델·심볼 | [데이터 모델·심볼 계약](docs/agent-contracts/data-model-and-symbol-contracts.md) | DB 구조, 심볼, API 클라이언트, 정책 YAML |
| 개발 참고 | [개발 참고 계약](docs/agent-contracts/developer-reference-contracts.md) | 환경, 테스트, 문제 해결, 참고 문서 |

## 유지 규약

새 기능은 관련 분야 계약에 같은 PR에서 추가한다. 새 안전 경계·계약이 생기면 이 파일의 최소 하드룰과 「계약 찾아보기」 표도 필요 시 같은 PR에서 함께 갱신한다. 계약 절의 제목에는 기능 이름과 hk/ROB ID를 넣어 절 목록과 검색으로 찾을 수 있게 한다.

## 브랜치 & PR 워크플로우

### 브랜치 보호
- **main**, **production** 브랜치는 보호됨 — 직접 push 금지
- 모든 코드 변경은 Pull Request를 통해 머지

### 브랜치 역할
- **main**: 개발 브랜치 (모든 PR의 base)
- **production**: 이전 배포 브랜치. 앱 이미지 빌드는 `main`에서 시작하고(`deploy.yml`), 이 브랜치 push는 `build-caddy.yml`만 실행한다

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
5. 배포: `main` push의 전체 스위트가 초록이면 이미지 빌드와 pi 배포가 이어진다(보류 조건은 [개발 참고 계약](docs/agent-contracts/developer-reference-contracts.md)의 「pi 자동 배포」)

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
PR 의 `PR gate` 초록은 이 증거를 충족하지 않는다. Branch protection 편집은 운영자 전용이다
(`docs/runbooks/ci-required-aggregator.md`).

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

프로덕션 DB 역할과 GRANT는 R18 및 [개발 참고 계약](docs/agent-contracts/developer-reference-contracts.md#789-프로덕션-마이그레이션-역할)을 따른다.
