# 승인·shadow 계약

작업이 이 분야에 닿으면 관련 절을 처음부터 끝까지 읽는다. 절차는 루트 `AGENTS.md` 의 「작업 시작 전 필독 계약」이다. 아래 목차는 일부 절만 담으므로 `grep -nE '^#{2,3} '` 로 전체 절 목록을 본다.

## 목차

- Telegram 승인 콜백 durable inbox (W5)
- 매수 게이트 A/B shadow (ROB-1301)
- /trader 승인 대기함 (task 890 PR A)
- 자동승인 가격 폴백 (#1067)
- 주차자산 proposal-bound 자동 매도 (task 817)
- Telegram 알림 분리 + 자동승인 다이제스트 (ROB-1052)
- Toss US 확장세션 승인 창 (#1116)
- 전략 슬리브 — 실계좌 안의 전략별 예산·손실 한도 (ROB-1470)
- 운영자 워치리스트와 전략 레지스트리 (hk 7454)
- 보드 전략 승인·일시정지 API (hk 8221)
- Kiwoom 모의 한 계좌를 여러 전략이 나눠 쓰기 (hk 5421)
- Kiwoom 모의 제안 집행 (hk 4732/4754 / 3797 T-P5/T-P8)

## 기준 원문 계약

### Telegram 승인 콜백 durable inbox (W5)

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

`POST /trading/api/telegram/callback` 은 지금까지 승인 워크플로 전체(재검증 →
브로커 제출 → Telegram 메시지 수정)를 **요청 스레드 안에서 인라인 실행**했다.
Sentry 프로덕션 7일 실측: n=44, avg 3.365s / p50 2.738s / p95 12.707s / max
13.593s, child 집계는 `http.client`(359 spans, 86.90s)가 DB(3,106 spans, 4.47s)를
압도. 더 큰 문제는 지연이 아니라 **내구성**이다 — taskiq-redis `ListQueueBroker`
는 LPUSH/BRPOP 이라 워커가 죽기 전에 메시지가 Redis 에서 이미 사라진다.

**PostgreSQL 이 권한자, TaskIQ 는 opaque job UUID 를 나르는 best-effort 깨우기.**
Redis 를 잃으면 지연을 잃지 클릭을 잃지 않는다.

- **테이블**: `review.telegram_callback_inbox` and
  `review.telegram_callback_recovery_cursor` (`app/models/telegram_callback_inbox.py`)
- **마이그레이션**: `alembic/versions/20260821_w5_telegram_callback_inbox.py` (additive)
- **패키지**: `app/services/order_proposals/callback_inbox/` — `contracts`(닫힌 어휘·digest·lock key) ·
  `repository`(service 전용) · `service`(유일한 writer) · `locks`(job advisory lock) ·
  `ingress` · `worker` · `recovery` · `observability`(텔레메트리 allowlist) ·
  `result_boundary.py` · `taskiq_receiver_boundary.py`
- **TaskIQ**: `app/tasks/telegram_callback_inbox_tasks.py` — `order_proposals.telegram_callback_job`
  (per-job) + `order_proposals.telegram_callback_recovery` (**scheduleless 출고**)
- **런북**: `docs/runbooks/telegram-callback-durable-inbox.md`

Accepted canonical inputs retain the post-normalization execution core and the
pre-existing downstream authorization gates. Normalization now also adds the
R37 exact numeric identifier trust boundary before durable authority or core
execution. Published-binding preflight, single-use nonce, commit lease,
target-mutation lock, approval hash, and fresh preview remain downstream gates.

**게이트 3개 전부 default false**:
- `ORDER_PROPOSALS_TELEGRAM_CALLBACK_DURABLE_ENABLED` — durable ingress
- `ORDER_PROPOSALS_TELEGRAM_CALLBACK_WORKER_ENABLED` — per-job 워커
- `ORDER_PROPOSALS_TELEGRAM_CALLBACK_RECOVERY_SCHEDULE_ENABLED` — 복구 스윕 cron **및** 실행

🔴 durable ingress 는 worker/recovery 게이트가 **둘 다** 켜져 있지 않으면 sanitized
503 으로 트래픽을 거부한다(설정 레벨 가드 — **프로세스 생존 확인은 런북 §4 절차**).
활성화 순서: 마이그레이션 → 코드 배포 → worker 게이트 → recovery 게이트 + **스케줄러
재시작**(schedule 라벨은 import 시점 고정) → ingress 게이트.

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

**데이터 최소화 = 스키마 속성**: raw Telegram `Update` 저장 안 함(JSON/JSONB/ARRAY
컬럼 자체가 없음). terminal 도달 즉시 권한/PII 11개 컬럼 NULL — DB CHECK 2개가 강제
(`terminal_scrubbed` / `active_reconstructable`, 둘 다 `CASE WHEN … THEN … ELSE true END`
+ `IS NULL`/`IS NOT NULL` 이라 SQL `UNKNOWN` 이 통과 못 함). 살아남는 건 `update_digest`
(도메인 분리 일방향 dedupe tombstone) · closed-category `outcome`(unknown raw reason은
고정 `unclassified`) · 닫힌 `error_class` 뿐.
W5 애플리케이션 payload에는 canonical job UUID만 들어간다. producer wire
shape는 테스트로 기계 검증되며, 결과·로그·Sentry에는 endpoint별 닫힌
안전 projection만 남는다.

**R37 identifier boundary**: `callback_query.from` 자체가 exact built-in
`dict`여야 하며, `from.id`는 필수 exact built-in `int`이고
`1..2**52-1`만 허용한다. `update_id`는 `None` 또는 exact built-in `int`이며
`1..2_147_483_647`만 허용한다. callback id가 primary여도 present update id는
항상 검증한다. bool·subclass·string·coercible 값은 durable authority 전에
거부한다. DB user id는 canonical decimal `Text`이고 worker는 exact `int`로만
복원하며 active row는 이를 필수로 한다. `callback_query_id`가 있으면
delivery identity primary이고 valid `update_id`는 callback id가 없을 때만
fallback이다. `update_identity_digest`는 별도 active 검증 필드라 같은
callback id의 변경된 update id는 second job이 아니라 conflict이다. terminal
scrub은 `update_identity_digest`를 제거하고 `update_digest` one-way dedupe
tombstone은 남긴다.

**TaskIQ receiver/result boundary**: job wire는 canonical lowercase hyphenated
UUID string 하나의 positional arg와 빈 kwargs, recovery wire는 완전한 empty
envelope다. exact 두 W5 task name은 formatter-load 단계에서 첫 decoded-message
debug/Sentry surface 전에 sanitize되고 마지막 middleware가 다시 sanitize한다.
incoming labels/label-type metadata는 버려지며 SmartRetry는 이 callback들의
retry authority가 아니다. malformed job은 fixed `invalid_job_id`, malformed
recovery는 fixed `error`이고 result/status/worker/recovery projection은 닫힌
어휘다. Untrusted inbound args/kwargs/labels are collapsed on formatter load
before the first decoded-message log/Sentry surface; only canonical producer
envelopes are intentionally emitted. Worker/recovery extras and exception
strings never enter the W5 result backend or W5 logs/Sentry. task body는 exact CancelledError/KeyboardInterrupt/SystemExit만
private category-only signal로 축약해 SmartRetry에 exception을 주지 않는다. final W5
post_execute는 Receiver의 task-exception catch 이후, result save 이전에 fresh safe
exact control을 raise하며 result backend save 및 ack-capable broker의 WHEN_SAVED
ACK 단계에 도달하지 않고 Receiver error log도 없다. `CancelledError`는 해당
callback만 끝내며, TaskIQ result save/ACK와 독립적인 durable
판정은 3개 DB marker와 recovery가 맡는다. shared `auto-trader` worker process에는
신호를 보내지 않는다. 나머지 failure는 fixed safe result로 collapse된다.

Recovery UUID materialization은 exact stdlib `uuid.UUID` 또는 exact
`asyncpg.pgproto.UUID`만 허용한다. owning base descriptor를 통해 fresh stdlib
UUID로 복사하고 subclass/spoof/malformed 값은 render 없이 거부한다. asyncpg는
stdlib fast path 뒤에 lazy import하며 malformed candidate는 bounded
scanned/claimed error slot 하나를 소비한 뒤 sweep을 계속한다.

🔴 **advisory lock 은 브로커 fencing 이 아니고**, PostgreSQL 재시작을 가로지르는 분산
락도 아니다. pending/processing 행은 그 수명 동안 최소 PII 를 보유한다. 실제 프로세스
활성화는 post-deploy 리스크다. 한계는 런북 §7.

### 매수 게이트 A/B shadow (ROB-1301)

> 하드룰에서 은퇴 (retired from hard rules 2026-12-14). 기존 계약을 아래에 보존한다.

12. **매수 게이트 A/B shadow (ROB-1301)**: variant B는 순수 기록이다.
    라이브 게이트 문언·주문·워치·제안 승격 금지. 채점 전 중간값으로 정책
    변경 금지. 스케줄러/자동화 트리거로 연결하지 마라. Q6 epoch의
    `collection_armed_at`/고정 28일 경계/policy projection hash는 변경 금지이며,
    `first_valid_record_at`으로 시작점을 옮기지 마라. 0건도
    `INSUFFICIENT_SAMPLE / NO_FIRING`으로 종료하고 readiness는 창 종료와 전 사건
    성숙의 AND다. caller wiring은 epoch marker serving 뒤 별도 PR에서만 한다.

KR/US 매수 스크리닝의 **variant B(moderate+ 지지)** 는 계좌 불사용 shadow
실험이다. Variant A(strong 지지 필수)가 라이브 게이트이며 문언·집행은 불변.

- **패키지**: `app/services/buy_gate_ab_shadow/` — 사전등록 스펙·A/B 대칭
  평가·`shadow_buy` forecast 태깅·4주 채점 공식. DB/브로커/제안/워치 import 없음.
- **MCP**: `evaluate_buy_gate_ab_shadow` — observation-only. B-only 후보는
  `forecast_save` kwargs만 반환하고 도구 자체는 쓰지 않는다.
- **금지**: shadow → 제안·주문·워치 승격 0. 채점 전 중간값으로 정책 변경 0.
  승격·자동화 트리거 0. 스케줄러 등록 0.
- **런북**: `docs/runbooks/buy-gate-ab-shadow.md`
- **플레이북**: `docs/playbooks/trading-decision-playbook.md` §3.2 (lane
  sequence 아님)
- **Q6 activation epoch (ROB-1331)**: versioned addendum
  `rob-1331-q6-activation-epoch.v1` + immutable singleton
  `review.buy_gate_ab_collection_epoch`. `collection_armed_at=2026-08-30T09:17:36+09:00`
  → 다음 공통 완전 세션 `collection_start=2026-08-31` → 28일 고정 창
  (`collection_end_exclusive=2026-09-28`). `first_valid_record_at`은 nullable
  관측값이며 경계 입력이 아니다. 0건도 `INSUFFICIENT_SAMPLE / NO_FIRING`으로
  종료한다. `scoring_ready = collection_window_closed AND all_events_matured`.
  policy projection SHA-256은 spec/forecast/DB marker에 동일하게 봉인된다.
  🔴 caller wiring은 marker의 merge·배포·migration·독립 리뷰 뒤 별도 PR에서만 한다.
  ROB-1331 PR 자체에는 caller/scheduler/실행 배선이 없다.


### 주차자산 proposal-bound 자동 매도 (task 817)

`expanded` 자동 승인에서는 저장된 proposal의 명시적 계좌가 브로커 선택 계좌와
일치하고 계좌별 주차 계측이 유효할 때만, 닫힌 SGOV/BIL/459580/357870
symbol·account-mode·market 튜플의 live 지정가 SELL을 평균단가·손익 증명 없이
허용한다. 일반 주차 매도에는 `funding_target`이 필요하지 않다. 현금 부족 또는
운영자 지시가 운영상 이유이며, 제안에는 이를 설명하는 veto thesis가 있어야 한다.
task 765의 Toss 명시 계좌·브로커 계좌 목록 검증이 선행되어야 한다.

`policy_deviation` 전체 필드 스캔, veto 가능한 계좌·시장, USD 10,000/KRW
10,000,000 단건 상한, 신선한 preview, 현재가 대비 2% 지정가 하한, 보유 수량,
브로커 이중 게이트, 재검증, veto 카드가 유지된다. KR은 XKRX 정규장 안에서만
dispatch와 send가 가능하다. 계좌 누락·불일치 또는 계측 실패는 자동 승인 없이
사람 승인 카드로 간다. 직접 주문 API, 기존 `cash_funding` 증거 계약,
default-disabled 게이트, 스케줄러는 바뀌지 않는다. 자세한 운영 경계는
`docs/runbooks/order-proposal-auto-approve-expand.md` §10을 따른다.

### /trader 승인 대기함 (task 890 PR A)

trader.robinco.dev `/trader` 페이지의 승인/기각/손절 2클릭 버튼은 **새 승인 경로가
아니다** — 기존 `/invest/api/approvals/{id}/{approve|deny|loss-cut-confirm}`
(`handle_web_approval`)만 호출하며, 그 함수는 Telegram 콜백과 같은
`_handle_approve`/`_handle_deny`/`_handle_loss_cut_first_click` 을 부른다
(`tests/services/order_proposals/test_trader_page_same_approval_path.py`).
🔴 `/trading/` 은 CSRF 면제 경로이므로 이 페이지용 상태 변경 라우트를 `/trading/api/trader/`
에 추가하지 마라. 목록 포함 규칙의 단일 정본은
`app/services/trader_page/approval_inbox.py::inbox_block_reason` 이다(자동승인·만료·
nonce 소비·미게시·알림 카드 제외). `INVEST_APPROVALS_ENABLED`/
`INVEST_LOSS_CUT_APPROVAL_ENABLED` 기본 false 유지. 런북: `docs/runbooks/trader-page.md`.

### 보드 승인 채널 (hk 8469)

결정 `decision/2026-12-05/at-board-order-approval` 1항. 주문 제안을 Telegram 없이 board.robinco.dev 에서 승인하는 채널이다. 🔴 새 제출 경로가 아니다 — 허용된 POST 는 `handle_web_approval`(Telegram 콜백·/invest 웹 승인과 같은 코어: 게시 바인딩, 단일 사용 nonce, commit lease, approval hash, 새 preview, 가드)을 부른다. 게이트·상한·손실매도 가드·자동승인 규칙은 바뀌지 않는다.

- **채널 선택**: `review.order_proposals.approval_channel`(`telegram`|`board`, 마이그레이션 `20261205_hk8469_board_channel`, 추가형). `create_proposal(approval_channel=)` 이 정하고, 없으면 `ORDER_PROPOSALS_DEFAULT_APPROVAL_CHANNEL`(기본 `telegram`)이다. `telegram` 은 NULL 로 저장되어 기존 행과 같다. downgrade 는 `board` 행이 있으면 거부한다.
- **게시**: `send_proposal_for_approval` 은 `board` 제안에 nonce·card kind(`manual`)·membership digest·valid_until 바인딩을 server-local `web` dispatch 채널로 게시하고 Telegram 메시지를 보내지 않는다(Telegram allowlist 불필요). 승인창 policy stamp 는 Telegram 카드와 같이 `source_asof` 에 남는다. `telegram` 채널의 호출 순서와 결과는 바뀌지 않는다(골든 테스트). 손절 두 번째 단계(`loss_cut_confirmation`)는 기존 웹 경로 그대로 `web` 채널에 게시된다.
- **라우트** `/trading/api/order-approvals/`: 보드는 `place` 제안만 다룬다(기존 `action=NULL` 도 place). `GET pending`은 `inbox_block_reason` 이 허용하는 place 행만 반환하고 count도 그 행만 센다(채널 무관). `GET {id}`는 cancel·replace를 404로 숨긴다. `POST {id}/approve|deny|loss-cut-confirm`은 cancel·replace를 쓰기나 코어 호출 전에 409 `board_action_unsupported`로 거부한다. Telegram 경로는 바뀌지 않으며, 대상 주문 스냅샷을 검토하는 cancel·replace 보드 승인은 hk 8489 후속이다. 응답 행에 `nonce`(미사용일 때만)·`approval_hash`(= `approval_dispatch_membership_digest`)·`approval_channel` 이 붙는다.
- 🔴 **게이트(모두 DB 접근 전, `AuthMiddleware`)**: `ORDER_APPROVAL_BOARD_ENABLED` 정확히 `"true"`(아니면 404) → `ORDER_APPROVAL_BOARD_TOKEN` 미설정·다른 `*_TOKEN` 설정과 같은 값·`ORDER_APPROVAL_OPERATOR_EMAILS` 에 유효한 이메일 없음이면 403 → `X-Order-Approval-Token` 불일치 401 → `X-Operator-Email` 이 정확히 한 개이고 목록에 있어야 한다(아니면 403). 세션 쿠키는 대체가 아니다.
- **POST 본문**: GET 에서 읽은 `nonce`·`approval_hash`(손절 두 번째 단계는 첫 클릭 응답의 `confirmation_token` 도). 사용된 nonce 는 `nonce_used`, 바뀐 바인딩은 `binding_stale`, 바인딩 없음은 `binding_missing`(409), 없는 제안은 `proposal_not_found`(404) — 코어를 부르기 전에 거부한다. 승인 기록의 주체는 `board:<email>` 이다(`approved_by_channel` 은 `web`).
- **범위 밖**: 계획에서 제안 만들기, 보드 UI, 게이트 켜기. 자동승인 veto 알림·재확인(`reconfirm`) 카드는 기존 Telegram 경로 그대로다.

### 보드 주문 요청 (hk 8471)

결정 `decision/2026-12-05/at-board-order-approval` 2항. 보드 후보 상세의 주문안(저장된 레벨 플랜 한 행)을 주문으로 만드는 유일한 입구다. 🔴 조회·미리보기에서는 제안도 주문도 생기지 않는다. 게이트·상한·손실매도 가드·E1·자동승인 규칙은 바뀌지 않는다.

- **표면** `/trading/api/order-requests`: `GET /preview?plan_id=<id>[&account=]`(읽기 전용 트랜잭션), `POST` 본문 `{plan_id, account, request_id}`(닫힌 본문, `request_id` 는 `[A-Za-z0-9][A-Za-z0-9_.:-]{7,63}`). 구현 `app/routers/order_requests.py`, `app/services/order_requests/`.
- 🔴 **게이트(DB 접근 전, `AuthMiddleware`)**: `ORDER_REQUESTS_ENABLED` 정확히 `"true"`(아니면 404) → hk 8469 와 같은 보드 토큰·운영자 이메일 규칙(같은 함수 `_refuse_board_operator`; `ORDER_APPROVAL_BOARD_TOKEN`/`ORDER_APPROVAL_OPERATOR_EMAILS`). `ORDER_APPROVAL_BOARD_ENABLED` 는 이 게이트에 필요 없고 실계좌 생성에만 필요하다.
- **계좌(플랜 시장별)**: `kr` 실계좌 `kis_live`·`toss_live`, 모의 `kis_mock`·`kiwoom_mock`; `kr_nxt` `kis_live`·`toss_live`; `us` 실계좌 `kis_live`·`toss_live`, 모의 `kiwoom_mock_us`·`alpaca_paper`(매수만); `upbit` `upbit`. `us_day` 와 바이낸스 데모 시장에는 계좌가 없다. 계좌 전용 플랜 묶음(`params.account`, hk 8051)은 그 계좌만 받는다.
- **주문 형태**: 저장된 v2 `active` 행만. 매수 행은 매수 지정가(`order_price.lower_bound`) 지정가 매수, 감축 행은 익절 목표(`upper_bound`) 지정가 매도다(손절 다리는 표시만 하고 주문하지 않는다). 수량은 플랜 수량, 만료는 플랜 `valid_until`, 귀속 `strategy` 는 `level_plan.<rule_version>`. 예상 비용은 정책 `order_proposals.auto_approve.round_trip_cost_bps` 를 명목에 곱한 값이고 `basis="estimated"` 와 정책 버전·hash 를 싣는다(읽기 실패는 null + `policy_unreadable`). 시세는 **저장된** 1분봉 종가(KR research KRX/NTX, US 상장 거래소, Upbit `crypto_candles_1m`; 7일 이내, backfill·promote 제외)와 `first_received_at` 이며 없으면 null + `no_recent_stored_quote`·`quote_read_failed`·`quote_source_unsupported`. 라이브 호가 조회는 없다.
- **거절 코드(모두 쓰기 전, HTTP 409, `plan_not_found` 만 404)**: `plan_not_found`, `plan_not_executable`(v2 이전·주문 규칙 없음), `plan_not_active`, `plan_expired`, `plan_superseded`(같은 시장·종목의 더 높은 `plan_version`), `plan_order_incomplete`, `account_not_allowed_for_market`, `plan_side_not_supported`, `plan_mock_only`, `board_channel_disabled`, `order_proposals_disabled`, `proposal_refused`(기존 제안 서비스의 가드, 사유 동봉), `mock_account_disabled`(누락 env **이름만**), `mock_preflight_refused`, `mock_account_busy`, `request_id_conflict`.
- 🔴 **`plan_mock_only`**(ESC 755137): `mock_only=true` 플랜의 실계좌 요청은 쓰기 없이 거절한다. 실계좌 자격은 워치리스트가 정한다(레벨 플랜 계약, 종목 예산 포함). 응답 `remedies` 는 `watchlist_add_enables_live_next_plan`(US 는 `us_plan_strategy_must_be_live_in_registry` 추가). 모의 계좌 요청은 허용한다.
- **실계좌**: 한 트랜잭션에서 기존 유일 writer `create_proposal(approval_channel="board", proposer="board:<email>", strategy, thesis, valid_until=min(플랜 만료, 다음 KST 자정))` 와 요청 행을 쓰고 커밋한 뒤 `send_proposal_for_approval`(메시지 없음)로 게시한다. 🔴 자동승인이 있는 `dispatch_proposal` 을 부르지 않으며 브로커 호출은 0이다. 결과 `pending_operator_approval` · `not_published`(승인창 코드 등; 제안은 남아 있고 `order_proposal_redispatch` 가 다시 게시할 수 있으나 그 도구는 `ORDER_PROPOSALS_TELEGRAM_ENABLED` 를 요구한다) · `unresolved`(게시 중 예외).
- **모의**: 쓰기 전에 계좌 게이트와 사전 점검(Alpaca paper: 기존 env 게이트·paper URL·예상 계좌, 계좌 `ACTIVE`·권한 필드, 호가 단위, 거래 가능, 같은 종목의 열린 매도 없음, buying power, 계좌 advisory lock)을 하고, 요청 행(claim)을 커밋한 뒤 **한 번** 보낸다. KIS 모의는 공개 mock 도구와 같은 `_place_order_impl(is_mock=True, reserve_mock_derived_idempotency=True)`, 키움 모의는 기존 `place_kiwoom_mock_order`/`_us`(둘 다 같은 날 동일 내용 주문은 하나), Alpaca paper 는 `MockStrategyRecorder` journal(`planned`→`sending` CAS) 뒤 지정가 DAY 매수 하나(`meta.source="order_request"`; 레벨 플랜 모의 실행기가 가져가지 않으며 이후 대사·손절 관리는 자동이 아니다). 결과 `accepted`·`rejected`(전송 전 거부가 증명됨)·`uncertain`. 🔴 `uncertain` 과 결과 행 없는 claim(`unresolved`)은 다시 보내지 않는다. 응답에는 브로커 메시지·주문번호가 없다.
- **멱등**: 같은 `request_id` 는 저장된 결과를 `replayed=true` 로 돌려주고 아무것도 쓰거나 보내지 않는다. 다른 `plan_id`·`account` 면 `request_id_conflict`.
- **저장**: `review.order_requests`·`review.order_request_results`(마이그레이션 `20261205_hk8471_order_requests`, 추가형, UPDATE·DELETE·TRUNCATE 모든 역할 거부, `at_app` 조건부 SELECT·INSERT, 행이 있으면 downgrade 거부). 유일 writer `app/services/order_requests/store.py`. 마이그레이션 적용과 게이트 켜기는 운영자 몫이다.
- **KIS 모의 중복 (hk 8493)**: 명시 수량·가격의 지정가 요청은 보유·호가·현금 사전 점검 전에 정규화된 당일 예약을 조회한다. 새 송신은 기존 사전 점검과 원자적 선점을 통과하며, INSERT 충돌 시 같은 트랜잭션에서 충돌 행 ID를 확인한다. 중복 요청은 보내지 않으며 `rejected` 가 아니다. 그 예약을 가진 보드 요청의 저장 결과를 그대로 재생하고(`detail.reason=duplicate_order_intent`, `replayed_from`), 소유 요청을 알 수 없으면(전송 중, 다른 표면, 읽기 실패) `uncertain` 이다.
- **Alpaca paper 송신 전 거절 (hk 8493)**: 계좌 조회 전에 현지 세션과 만료를 확인한다. claim 전에 `plan_expired`, 또는 `mock_preflight_refused` 의 `us_session_closed`(XNYS 정규장 밖)·`paper_clock_stale`·`paper_market_closed`·`opposite_open_order`(열린 매도 주문 또는 저널의 `sending`/`uncertain` 매도)·`opposite_open_short`·`opposite_short_unresolved`(저널의 열린·미확정 숏)·`journal_read_failed`. 계좌 포지션은 읽지 않는다(hk 8212 패턴). 저널의 종목 변경은 미확정 매도 leg의 송신 종목과 검증 시점까지 열린 숏 episode의 잔여 수량 검사에 반영한다. POST 직전에 세션·만료를 다시 보며, 그때 벗어나면 `no_order_proven` 인 `rejected` 다.
- **상태 조회 (hk 8493)**: `uv run python -m scripts.order_request_status --request-id <id>` 는 READ ONLY 로 저장 요청과 그 모의 leg 의 원장·저널 행을 보여 준다. 쓰기·브로커 호출·재송신은 없다. 행 없음은 "주문 없음"의 증거가 아니다. KIS와 키움은 저장된 원장 행 ID를 사용하며, ID가 없으면 모의 place 원장에 남긴 요청 참조로 조회한다. KIS 중복은 같은 예약 행 ID의 저장 결과만 연결하며, 예약 키만 있는 기존 중복은 연결하지 않는다. Alpaca `sending`/`uncertain` leg 는 운영자가 paper 계좌에서 `client_order_id`(= `mock_ref`)를 조회해 확인하며, 저널 자동 갱신은 없다.
- **범위 밖**: 보드 UI(hk 8472), 자동승인 변경, 게이트 켜기, 모의 주문의 이후 관리.

### 주문 초안함 (hk 8543)

운영자 요청 2026-12-07. dots·디자인 세션이 매수/추가매수/감축/현금확보 후보를 여러 개
초안으로 저장하고, 운영자는 보드에서 비교해 고른 것만 제출한다. 이 절은 **초안 저장
계층과 그 생성기(D4a hk 8546), 읽을 때 파생하는 상태·현금 뷰·선택 기록(D4b hk 8577),
차트 주문표 저장(hk 8989)**을
정한다 — 제출(D2 hk 8544)과 보드 화면(D3 hk 8545)은 범위 밖이다.

🔴 **초안은 제안도 주문 요청도 아니다.** 저장은 주문·주문 제안·텔레그램 메시지·자동승인·
자금 예약·E1 의도·Fillwire 감시 어느 것도 만들지 않는다. hk 8471 `review.order_requests`
는 모의 요청이 즉시 송신되고 실계좌 요청이 보드 채널 제안을 만드는 경로이며, 이 초안
계층과 별개다.

- **표**: `review.order_drafts`(초안 **버전** 한 행)와 `review.order_draft_events`
  (버전별 append-only 사실: `withdrawn`·`superseded`·`skipped`). 마이그레이션
  `20261207_hk8543_order_drafts`(추가형, 새 객체 2개와 트리거 함수 1개)와
  `20261209_hk8577_draft_skipped`(이벤트 CHECK에 `skipped` 추가, 새 객체 없음,
  `skipped` 행이 있으면 downgrade 거부). hk 8989는
  `ck_order_drafts_source`에 `operator`를 `NOT VALID`로 추가한 뒤 후속 리비전에서
  검증하며, `operator` 행이 있으면 출처 CHECK를 좁히는 downgrade를 거부한다.
  두 표 모두 UPDATE·DELETE·TRUNCATE를 모든 역할에 트리거가 거부하고, `at_app`은 조건부
  SELECT·INSERT와 identity 시퀀스 USAGE만 받는다(하드룰 18). downgrade는 초안이나
  이벤트 행이 하나라도 있으면 거부한다.
- **초안 행**: `draft_key`(후보의 안정 정체성, 버전 간 동일) + `version`(1..n, 함께
  유니크), `kind ∈ buy|add_on|reduce|cash_raise`, `account_mode`(daily_plan
  `ACCOUNT_MODES` 그대로: `kis_live`·`toss_live`·`upbit_live`·`kis_mock`·`kiwoom_mock`·
  `kiwoom_mock_us`·`alpaca_paper`·`nh_mock`·`kis_futures_mock`), `market`·`session`
  (level_plans `MARKETS`·`PLAN_SESSIONS`와 `MARKET_VENUE_SESSIONS` 조합),
  `symbol`(`app/core/symbol.py`로 정규화: 주식은 `to_db_symbol`, Upbit은
  `to_upbit_symbol`), `side`(buy|sell, kind가 정한다), `trigger` jsonb({kind, params},
  없으면 가격 조건 없음), `limit_price`·`quantity`·`max_notional`·`currency`·
  `target_price`·`stop_price`·`reduce_basis`·`quote_price`·`quote_observed_at`(초안을
  쓴 시세), `valid_until`(필수 tz-aware), `group_key`(서로 대안인 초안이 공유; 없으면
  `draft_key`), `source ∈ dots|design_session|generator|operator`, `source_ref` jsonb, `note`,
  `created_by`, DB 시계 `created_at`. 수량·금액·가격은 정확한 decimal이다
  (`quantity` numeric(38,18), 나머지 numeric(38,12)). `quantity`와 `max_notional` 중
  최소 하나가 필요하고, `reduce`·`cash_raise`는 `reduce_basis`가 필요하다.
- **버전·이벤트**: `app/services/order_drafts/`가 유일한 writer다. `save_draft`는
  `draft_key`별 advisory lock 아래 다음 버전을 쓰고, 이전 버전이 있으면 같은
  트랜잭션에서 그 버전의 `superseded` 이벤트를 쓴다. `withdraw_draft`는 최신 버전의
  `withdrawn` 이벤트를 쓴다. 호출자가 트랜잭션을 소유한다.
- **open**: 초안은 최신 버전에 `withdrawn`/`superseded`/`skipped` 이벤트가 없고 `valid_until`이
  미래일 때 open이다. `list_drafts(open_only, market, account_mode, group_key)`는
  `draft_key`별 최신 버전을 먼저 고르고 그 버전에 필터를 적용한 뒤 `group_key`로 묶는다.
  `get_draft(draft_key)`는 모든 버전과 각 버전의 이벤트를 준다.
  `us_day` 초안은 `kis_live`·`toss_live` 계좌 모드와 `us_day` 세션을 사용한다.
- **거부 코드(쓰기 전, 닫힌 목록)**: `invalid_draft_key`·`invalid_kind`·`invalid_side`·
  `kind_side_mismatch`·`invalid_account_mode`·`invalid_market`·`market_account_mismatch`·
  `invalid_session`·`session_market_mismatch`·`invalid_symbol`·`invalid_valid_until`·
  `valid_until_past`·`invalid_quote_time`·`quote_incomplete`·`invalid_number`·
  `size_required`·`non_positive_size`·`non_positive_price`·`reduce_basis_required`·
  `invalid_trigger`·`invalid_source`·`invalid_source_ref`·`invalid_group_key`·
  `currency_market_mismatch`·`invalid_created_by`·`invalid_actor`·`invalid_note`·
  `draft_not_found`·`draft_not_open`·`operator_owned`·`invalid_expected_version`·
  `draft_version_changed`·`market_not_supported`·`account_not_supported`. 수량은 `NUMERIC(38,18)`, 가격·최대 주문금액은
  `NUMERIC(38,12)`에 반올림 없이 저장할 수 있어야 한다.
- **MCP**: `order_draft_save`·`order_draft_withdraw`·`order_draft_list`·
  `order_draft_skip`은 **DEFAULT 프로필에만**, 기본 off `ORDER_DRAFTS_ENABLED`(정확히
  `"true"`) 뒤에 등록된다. 출력은 저장된 행과 정확한 decimal 문자열이며 실패는 닫힌 거부
  코드다. MCP 저장에서 `source=operator`는 `invalid_source`로 거부한다.
  `save_draft`는 키 잠금 아래 `op:` 키와 최신 출처가 `operator`인 키(닫힌 버전 포함)에
  다른 출처의 저장을 `operator_owned`로 거부한다. 생성기는 해당 거부를 기록하고 계속한다.
  MCP 철회·건너뛰기는 운영자 초안에도 허용하며 이벤트에 호출자를 기록한다.
  레인 allowlist는 이 도구들을 광고하지 않는다(dots는 DEFAULT 표면을 직접 쓴다).
- **읽기 API**: `GET /trading/api/order-drafts?open=true&market=&account_mode=&group_key=`
  와 `GET /trading/api/order-drafts/{draft_key}`. 🔴 게이트는 DB 접근 전 `AuthMiddleware`
  에서: `ORDER_DRAFTS_ENABLED` 정확히 `"true"`(아니면 404) → hk 8469와 같은 보드 토큰·
  운영자 이메일 규칙(같은 함수 `_refuse_board_operator`). 세션 쿠키는 대체가 아니다.
  두 라우트는 `REPEATABLE READ READ ONLY` 트랜잭션(8초 statement timeout)에서 읽고
  `group_key`로 대안을 묶는다. 목록 응답은 아래 hk 8577 파생 필드를 함께 싣는다
  (단건 `/{draft_key}` 응답은 저장 행만이다).
- **차트 주문표 저장 API (hk 8989)**: `POST /trading/api/order-drafts`에도 위
  기본 off 게이트와 보드 토큰·`X-Operator-Email` 규칙이 DB 접근 전에 적용된다.
  필수 JSON 필드는 `draft_key`(`^op:[A-Za-z0-9_.:-]{8,64}$`),
  `kind`(`buy|add_on|reduce|cash_raise`), `market`(`kr|kr_nxt`),
  `account_mode`(`kis_live|toss_live`), 시장에 맞는 `session`, 국내 단축코드
  `symbol`, `limit_price`(양의 정확한 십진 문자열, 가격대별 KRX 주권 호가단위),
  `quantity`(양의 JSON 정수), `valid_until`(시간대가 있는 미래 시각)이다.
  선택 필드는 `target_price`·`stop_price`(양의 정확한 십진 문자열),
  `reduce_basis`(매도에서만 사용, 기본 `operator_ticket`), `note`, `group_key`다.
  `side`는 kind에서 정하고, `currency=KRW`, `source=operator`,
  `created_by=board:<operator email>`은 서버에서 채운다.
  성공 응답은 HTTP 200 `{success, draft, replayed}`이며, `draft`는 저장된 버전이다.
  같은 키의 최신 열린 버전과 정규화 필드가 같으면 쓰기 없이 `replayed=true`를
  반환한다. 잠금 대기 후 만료 시 재전송·저장 모두 `valid_until_past`로 거부한다.
  선택 입력 `expected_version`은 저장·비교에서 제외하고, 음수나 정수 이외의 값은
  SQL 전에 `invalid_expected_version`으로 거부한다. 재전송 판정 후 새 키는 0(기본값)일
  때만 생성하고 그 외에는 `draft_not_found`를 반환한다. 기존 키는 최신 버전과 다르면
  `draft_version_changed`, 일치해도 닫혔으면 `draft_not_open`으로 거부한다. 일치하는 열린
  버전만 갱신할 수 있으며 기존 타 출처의 `op:` 키도 이 규칙으로 인수할 수 있다.
  잘못된 입력은 HTTP 422이고, 미정의 JSON 키는 `extra_forbidden`,
  지원하지 않는 시장·계좌는 `market_not_supported`·`account_not_supported`다.
  상태 충돌(`draft_not_open` 등)은 HTTP 409다.
- 🔴 **무부작용**: `app/services/order_drafts` 패키지와 새 MCP·router 모듈은 브로커·주문·
  제안·dispatch·E1·원장·예약·Fillwire 모듈을 import하지 않는다(정적 import-closure
  테스트). DB 테스트는 여러 초안을 저장한 뒤 `review.order_proposals`·
  `review.order_send_intents`·`review.execution_intents`·`review.order_requests`와 모의
  주문 원장에 0행이 생김을 확인한다.
- **범위 밖**: 제출, 보드 UI, 텔레그램, 스케줄러, 게이트 켜기, 마이그레이션
  적용(운영자 몫).
- **생성기 (hk 8546)**: `app/services/order_draft_generator.py` 가 시장(`kr`·`kr_nxt`·`us`·
  `upbit`)마다 최신 live 레벨 플랜 배치(v2)를 읽어 위 초안 서비스만 부른다(주문·제안·E1·
  원장·예약 부작용 없음, 정적 import guard). 배치가 없으면 아무것도 쓰지 않는다. 실행은 수동
  `scripts/generate_order_drafts.py --markets kr kr_nxt us upbit [--commit]`(기본 드라이런은
  읽기 전용, `ORDER_DRAFTS_ENABLED` 가 정확히 `"true"` 가 아니면 거부)와, 점수 팔로워의 변경
  회차 레벨 플랜 생성 직후(게이트가 켜진 때만, 실패는 로그만 남기고 팔로워는 계속)다.
  - **결정표**: `active`·`live` 매수 행 → 시장을 허용하는 live 계좌마다 초안(kr·kr_nxt·us =
    `kis_live`·`toss_live`, upbit = `upbit_live`). kind 는 플랜의 `inputs.scoring_row_kind` 가
    `add_on` 이거나 `scoring_board` 가 `sell`(보유)이면 `add_on`, 아니면 `buy`.
    `limit_price` = `order_price.lower_bound`, trigger·수량·세션·`valid_until`(플랜 만료)은
    플랜 값, target·stop = `sell_target_price`·`stop_price`. `active`·`live` 감축 행 → 같은
    계좌에 kind `reduce`·side `sell`, `limit_price` = `sell_target_price`, stop·trigger·수량은
    플랜 값. `reduce_basis` 는 `held.reason`, 없으면 `held.take_profit.price_basis`
    (`swing_resistance`·`recent_range_target`; 활성 감축 행은 reason 이 없다), 둘 다 없으면
    초안 없이 `reduce_basis_unknown` 을 보고한다. 시세 필드는 스키마가 요구하지 않으므로
    비운다(라이브 호가를 만들지 않는다).
  - **보유 계좌 예외 (hk 8583)**: 레벨 플랜 생산자는 워치리스트에 없는 종목을 `account_type=mock`·
    `mock_only=true` 로 표시하지만, 감축 행은 실계좌가 그 종목을 보유하기 때문에 존재한다(수량은
    점수 회차의 보유 스냅샷이고 계좌별로 `held.quantity.accounts` 에 남는다). 그래서 live 배치
    (`params.account != "kis_mock"`)의 `state=active`·`side=reduce`·만료 전 행은 live 가 아니어도
    아래 조건에서 **보유한 live 계좌마다** 매도 초안을 낸다. ① `account_ref`(`<broker>:<16 hex>`,
    점수 보유 읽기가 쓰는 형식)의 broker 가 `kis`·`toss`·`upbit` 이면 각각 `kis_live`·`toss_live`·
    `upbit_live` 이고 그 시장이 허용하는 모드여야 한다. 그 밖의 ref 는 초안 없이 건너뛰고 보고서의
    `held_account_unmapped`(개수)·`held_account_unmapped_accounts`(`<symbol>:<ref>`)로 센다
    (매핑을 새로 만들지 않는다). ② 계좌의 보유 수량이 양수여야 한다. 수량 = min(계획 수량 × 그
    계좌의 보유 비중, 그 계좌 보유 수량)을 시장 단위로 내림(주식 정수 주, Upbit 1e-8)하고 0 이면
    초안이 없다. 계좌가 보유하지 않으면 그 계좌의 초안은 없다. `source_ref.held_account_override=true`
    로 보드가 구분한다. live 행은 기존 경로 그대로이고, mock 매수 행·watch·만료 행·kis_mock 배치는
    여전히 초안이 없다. 계좌가 더는 보유하지 않으면 그 열린 초안은 `held_account_absent` 로
    withdraw 한다. 버전 규칙(같은 `plan_version`·같은 실행 필드면 쓰기 0)과 hk 8580–8582 의
    withdraw·증명 규칙은 그대로다.
  - **키**: `draft_key` = `gen:<market>:<symbol>:<side>:<account_mode>`, `group_key` =
    `gen:<market>:<symbol>:<side>`, `source` = `generator`, `source_ref` = {`scoring_run_id`,
    `batch_id`, `plan_id`, `plan_version`, `rule_version`}.
  - **withdraw**: 그 키에 초안을 만들지 않는 상황이면 열린 generator 초안을 actor
    `system:draft_generator` 와 닫힌 사유로 withdraw 한다: `plan_watch`(watch 행),
    `plan_mock_only`(mock·demo·shadow), `plan_expired`, `plan_absent`(종목 행 없음 또는 그 방향
    행 없음). 🔴 계획 행은 **자기 방향의 초안만** 정한다(hk 8582: 매수 행은 매수 초안, 감축 행은
    매도 초안). 반대 방향 행은 `watch`·모의 여부와 무관하게 그 초안에는 행이 없는 것이라
    `plan_absent` 경로를 타며, 아래 두 보호(건너뛴 종목, 증명)가 그대로 적용된다.
    보유 조회 실패로 배치가 건너뛴 종목(`params.held.skipped_symbols`, 목록 없이
    `skipped_reason` 만 있으면 그 점수 회차의 매도 보드 전체)은 `plan_absent` 로 withdraw 하지
    않고 열린 초안 수를 `kept_holdings_unread` 로 보고한다.
  - **`plan_absent` 의 증명 (hk 8581)**: `plan_absent` 는 배치에 행이 없다는 사실에 기대므로 배치가
    후보 집합을 증명해야 한다(읽기에 실패한 계좌는 점수 회차의 매도 보드에 종목을 하나도 올리지
    않아 건너뛴 목록에도 없다). ① `params.scoring_run_id` 가 있고 `params.holdings_state` 가
    `ok`·`confirmed_empty`·`not_applicable` 이면 위 규칙 그대로다. ② 점수 회차 배치의
    `holdings_state` 가 그 밖의 값(`read_failed`·`unavailable`·`unconfirmed`·`not_recorded`)이거나
    키가 없으면, 그 종목·방향의 행이 없는 열린 `reduce`·`add_on` 초안은 남기고
    `kept_holdings_unread` 로 센다. `buy`(신규 진입) 초안은 위 규칙 그대로다. ③ `scoring_run_id` 가
    없는 배치(스크리너 폴백)는 어떤 초안도 `plan_absent` 로 withdraw 하지 않고
    `kept_unproven_batch` 로 센다. 남긴 초안은 `valid_until` 이나 증명하는 다음 배치까지 열려 있다.
    `plan_watch`·`plan_mock_only`·`plan_expired` 는 배치에 있는 같은 방향 행에 기대므로 바뀌지
    않는다.
    팔로워 로그는 두 개수를 함께 남긴다.
  - **버전**: 최신 버전의 `source_ref.plan_version`, `kind`, `reduce_basis` 가 같고 플랜 실행에서
    온 필드(세션·지정가·수량·trigger·target·stop·만료)가 같으면 쓰지 않는다. 생성기가 withdraw 한 초안
    (actor `system:draft_generator`)은 계획이 돌아오면 같은 `plan_version` 이어도 새 버전으로
    다시 저장한다. 운영자·dots 등 다른 actor 가 withdraw 한 초안은 다시 열지 않는다.
  - 🔴 최신 버전의 `source` 가 `generator` 가 아닌 초안은 supersede·withdraw 하지 않는다(같은
    키를 써도 마찬가지다). 시장별 advisory lock 으로 실행을 직렬화하고, 쓰기 전에 대상
    `draft_key` 를 잠근 뒤 다시 읽는다. `save_draft`·`withdraw_draft` 거부(와
    `reduce_basis_unknown`)는 종목별로 보고하고 실행은 계속하며, 그 키의 이전 버전은 그대로 둔다.
  - 🔴 **배치·회차 고정 (hk 9129)**: 생성기는 시장 잠금을 잡은 같은 트랜잭션에서 배치를 읽고
    `app/services/level_plans/batch_link.py` 로 검증한 뒤에만 저장·철회한다: 배치 `params.scoring_run_id`,
    모든 plan 행의 `scoring_run_id`, `review.candidate_scoring_runs` 의 같은 id(매핑된 점수 시장)가
    모두 일치해야 하고, 같은 시장의 generator 초안이 이미 쓴 배치보다 오래된 배치는 거부한다
    (`batch_older_than_processed`). 실패하면 그 시장은 아무것도 쓰지 않고 `failures` 에
    `batch_link:<사유>` 로 남는다. 그래서 점수 회차 없는 배치(스크리너 폴백, `--from-scoring-run` 없는
    빌드)로는 초안을 만들거나 철회하지 않는다. 팔로워는 plan 커밋에 성공한 시장만 그 `batch_id` 와 실제
    `run_id` 로 고정해 넘기고, 독립 CLI는 그 시점의 최신 배치를 같은 규칙으로 검증한다.
    `build_level_plans --from-scoring-run` CLI 는 쓸 수 있는 회차가 없으면(6시간 초과 `latest` 포함)
    스크리너로 폴백하지 않고 그 시장을 실패로 끝내며 배치를 저장하지 않는다. 명시 id 는 같은 id 로
    해석돼야 한다. E1 레벨 플랜 발급도 같은 링크가 깨진 행을 `scoring_run_missing`
    (`detail.batch_link`)로 거부한다.
  - **한계**: live 행의 감축 초안 수량은 계획의 총 보유 수량이며 계좌별 몫이 아니다(보유 계좌
    예외 초안은 계좌별 몫) — 제출 단계(hk 8544)가 계좌의 실제 매도 가능 수량을 확인해야 한다.
- **파생 상태·현금·선택 기록 (hk 8577)**: 목록 응답이 읽을 때 계산하고 저장하지 않는다.
  🔴 저장 데이터만 읽는다(research 1분봉, `public.crypto_candles_1m`, 일봉,
  `review.account_value_snapshots`). 브로커 호출·시세 조회·쓰기가 없고 같은 `READ ONLY`
  스냅샷을 쓴다. 모르는 값은 null + 닫힌 사유이며 0이나 `false`로 채우지 않는다.
  - **상태**(open 버전만, 아니면 모두 null): `status`, `status_reason`, `price`,
    `price_observed_at`(1분봉 마감 또는 그 세션 정규장 종료), `price_source`, `distance_bp`.
    판정표 정본은 `app/services/order_drafts/status.py::derive_status`의 docstring이다.
    `today_possible`(`price_within_limit`: 매수는 가격 ≤ `limit_price`, 매도는 가격 ≥
    `limit_price` 또는 ≤ `stop_price`), `price_wait`(`price_outside_limit` + 정확한 십진
    문자열 bp, 또는 `session_closed`), `data_missing`(`no_price`·`price_stale`·
    `calendar_unknown`·`no_limit_price`). `no_limit_price`는 비교할 가격이 없는 초안(지정가
    없는 매수, 지정가·손절가 둘 다 없는 매도)이다.
  - **가격**: 초안 세션이 열려 있으면 그 세션의 마감된 1분봉 중 최신(마감 15분 이내,
    거래량 > 0, backfill·promote 제외)만 쓰고 일봉으로 대신하지 않는다. 오늘 세션 시작
    전에는 직전 거래 세션의 확정 일봉 종가다. 휴장·세션 종료·`valid_until`이 세션 시작
    이전이면 `data_missing`이 아니라 `price_wait`/`session_closed`다. `crypto_24h`는 항상
    열림이다. `us_day`는 저장된 시간표가 없어 신선한 `US_DAY` 봉이 있을 때만 판정하고
    없으면 `calendar_unknown`이다.
  - **현금** `cash[]`: open 초안이 있는 (`account_mode`, `currency`)마다 하나. 목록의
    `market`·`group_key`·`account_mode` 필터와 무관하게 모든 open 초안을 센다. `cash`는
    그 브로커 시리즈의 최신 계좌 스냅샷(`market='account'`) 값이며 주문가능금액이 아니다.
    스냅샷이 없거나(모의 계좌는 항상), 그 뒤 거래일이 1개보다 많이 시작됐거나(Upbit은
    달력일), 신원 미상·값 결측이면 null + `cash_unknown`. `open_buy_notional`은 open
    `buy`/`add_on` 초안의 `quantity × limit_price`(없으면 `max_notional`)를 합하되 같은
    `group_key`의 대안은 계좌마다 최댓값 한 번만 센다. 크기를 알 수 없는 초안이 있으면
    null + `notional_unknown`. `cash_after_all = cash − open_buy_notional`(음수 가능, 어느
    쪽이든 모르면 null).
  - **`skipped`**: `skip_draft(draft_key, version, actor, reason)`·MCP `order_draft_skip`이
    운영자가 본 버전을 건너뛰었음을 남긴다. 최신이 아니거나 열려 있지 않은 버전은
    `draft_not_open`, 없는 키·버전은 `draft_not_found`, `reason`은 필수다(`invalid_note`).
    생성기는 계획이 그대로면 그 버전을 다시 열지 않고, 계획이 바뀌면 새 버전을 쓴다.
  - **`touched_not_bought`/`touched_at`/`touched_reason`**(저장하지 않음, 목록의 모든 버전):
    버전 수명(`created_at` ~ `valid_until`·닫는 이벤트·현재 중 가장 이른 시각) 안에 온전히 든
    초안 세션의 저장 1분봉이 지정가에 닿았으면(매수 low ≤, 매도 high ≥) true와 첫 봉 시작
    (hk 8579). 닿은 봉이 없을 때 false는 **수명과 세션이 겹치는 모든 온전한 분이 저장돼
    있을 때만**이다(`level_plans/continuity.py`의 연속성 규칙: 가격 조건 없이 거래량 0 행도
    세고, `backfill`·`promote-` 배치는 제외). 아니면 null + `touched_at: null` + 닫힌
    `touched_reason`: `no_stored_bars`(수명 안에 저장 분봉이 하나도 없음),
    `coverage_gap`(일부만 있거나, 시간을 증명할 수 없거나, 봉 읽기가 실패),
    `session_not_started`(수명 안에 초안 세션의 온전한 분이 아직 없음 — 개장 전, 장 종료 뒤
    생성, 휴장, 1분 미만). true·false일 때 `touched_reason`은 null이다. 요구하는 분:
    `krx_regular` 09:00–15:20(종가 단일가 제외), `nxt_pre`·`nxt_after`·`us_pre`·
    `us_regular`·`us_post`는 각 세션 창, `crypto_24h`는 모든 분이다. `us_day`는 저장된
    시간표가 없어 닿은 봉이 없으면 항상 null이다. 지정가 없는 초안은 닿을 수 없으므로 같은
    증명이 있을 때만 false다. `chosen` 이벤트(hk 8544가 추가)가 있으면 봉과 무관하게
    false다. 🔴 봉이 닿은 것은 체결 증거가 아니다. 한계: ① KRX 15:30 단일가 봉은
    `KRX_REGULAR` 라벨이 아니어서 세지 않는다. ② 빠진 분은 공급자의 무체결 생략과 수집
    누락을 구분할 수 없어 공백이다(얇은 종목은 null로 남는다). ③ 장이 열려 있는 동안에는
    아직 수집되지 않은 최근 분 때문에 닿지 않은 open 초안이 null(`coverage_gap`)일 수 있다.

### 자동승인 가격 폴백 (#1067)
`toss_live` preview 의 `current_price` 가 없거나 null/blank 일 때만 자동승인
게이트가 `get_quote` 경로로 KIS 시세 1회를 읽어 **입력만** 대체한다 — 모든
게이트(캡·거리·tier·loss guard)는 그 값으로 그대로 돈다. 채택 조건: 같은
심볼·`instrument_type`, `source == "kis"`, `is_stale_price is False`(부재는
fresh 아님), `data_state == "fresh"`, 유한 양수 가격. US 는 `market_unsupported`.
결정에 `price_source`(`toss_preview`/`kis_quote_fallback`) 기록.

- **모듈**: `app/services/order_proposals/auto_approve_price_fallback.py`,
  `auto_approve.evaluate_auto_approve_eligibility(price_fallback=...)`,
  `dispatch.dispatch_proposal(price_fallback_fn=...)`
- 🔴 폴백 실패/stale 이면 같은 dispatch 에서 즉시 기존 카드(`price_or_quantity_missing`) —
  `price_context_message`(#1053) + 닫힌 `price_fallback_reason` 보존. **지연 재평가·재시도
  없음**(운영자 결정 #1083 B). 스케줄러/TaskIQ/detached task 추가 금지.
- **런북**: `docs/runbooks/order-proposal-auto-approve-expand.md` §11

### Approval batch health (ROB-1488)

수동 ROB-870 batch의 member writer 시각은 `added_at`이며 `processed_at`은
callback 결과 시각이다. ROB-1052 auto digest는 이 batch/member 테이블을 쓰지 않는다.
`scripts.diagnose_approval_batch_health`는 READ ONLY·8초 timeout의 SELECT 집계만 한다.
member 없는 batch는 `gap`이지만, manual/reconfirm 발송 후 member가 없는 경우는
설계상 제외도 가능하므로 `review`이지 writer 정지 증명이 아니다. 다른 member가 있어도
미등록 published card 또는 frozen unsent summary가 하나라도 있으면 `review`다.
skip/summary dispatch 증거를 확인하며, member 없는 batch의 `gap`이 우선한다. 등록 skip 로그는
닫힌 category만 남기고 UUID/승인창의 동적 상세를 reason 필드에 넣지 않는다.
등록·승인·callback의 판정과 반환값, 스케줄은 변경하지 않는다.

### Telegram 알림 분리 + 자동승인 다이제스트 (ROB-1052)

승인 카드(사람 판단 필요: manual/reconfirm/loss-cut/batch)는 항상
승인 allowlist 첫 chat으로 간다. 자동승인 카드는 `vc` veto 버튼을
달고 notices 목적지로 가므로, `ORDER_PROPOSALS_TELEGRAM_NOTICES_CHAT_ID`가
설정되면 그 chat도 `ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR`에
들어 있어야 한다 — 빠져 있으면 notices chat에서 온 모든 veto tap이
chat_not_allowed로 거부된다. 자동승인·체결·만료 알림은
`ORDER_PROPOSALS_TELEGRAM_NOTICES_CHAT_ID` /
`ORDER_PROPOSALS_TELEGRAM_NOTICES_THREAD_ID`가 설정됐을 때만 그 목적지로
가며, 미설정이면 종전 팬아웃과 바이트 동일하게 동작한다. thread id는
양의 정수만 유효하고, notices chat 없이 malformed/zero/negative면
전체가 미설정으로 간주된다(notices chat이 있으면 chat-only로
degrade). thread만 설정되면 chat은 allowlist 첫 항목으로 fallback한다.

자동승인 알림의 라운드 키는 `open_auto_digest_round()` 스코프 하나다 —
현재 `support_reserve_net_consume`의 post-commit dispatch 루프와
`apply_decision_table`의 행 루프만 감싼다. 라운드 안의
`dispatch_proposal`은 카드 발송 대신 item을 버퍼하고
`ApprovalDispatchState.PENDING`을 반환하며, 스코프 종료 flush가
Telegram UTF-16 4096 한계 안쪽으로 chunk를 만들어 한 메시지(필요시
연속 chunk)로 보낸다. item 0개면 아무것도 보내지 않고, 라운드 밖
standalone dispatch는 즉시 발송으로 유지된다. flush 실패는 item마다
standalone과 동일한 durable 최종 처리(attempt fence, 브로커 cancel
보상, `record_auto_notification_failure`) + Discord operator alert +
`collector.outcomes` 기록이며, 호출자의 `pending` 결과는 scope 종료 후
실제 outcome으로 reconcile된다. 공유 digest의 veto tap은
`source_asof["auto_digest"]` 멤버를 재조회해 digest를 재렌더하므로
형제 item의 살아있는 `vc` 버튼이 유지된다(standalone 카드는 종전
wipe-edit 그대로). 만료는 승인 카드를 원 위치에서 편집하고, notices가
설정됐을 때만 동일 본문을 별사본으로 보낸다(best-effort, 예외 삼킴).
콜백 인가·nonce 단일소비·loss-cut 2클릭 규칙은 변경되지 않는다.

### Toss US 확장세션 승인 창 (#1116)

정책 키 `order_proposals.approval_window.toss_live_us_sessions`
(`config/trading_policy.yaml`, 스키마 `OrderProposalApprovalWindowPolicy`)가
`toss_live`/`equity_us` 제안이 쓸 수 있는 토스 US 세션을 정한다. 🔴 기본값
`[regular]` 은 기존 하드코딩(정규장 전용)과 결정·policy stamp 가 바이트 동일하다.
운영자가 정책 PR 로 `pre`/`post` 를 더할 때만 LIMIT `place` 제안에 그 세션이 열린다
(`regular` 필수, 토스 데이마켓은 어휘에 없음, MARKET·replace·cancel 은 정규장 전용).
hk 8463(2026-12-05 운영자 요청 "미국장 애프터 장 등에서 실전투자")으로 배포 값은
`[pre, regular, post]` 이다. 코드 기본값은 그대로 `[regular]` 이고, 카드는 여전히 운영자가
한 건씩 승인한다. 🔴 자동승인(auto) 경로는 토스 US 정규장에서만 돈다: `dispatch_proposal` 은 세션이
`regular`(또는 보호 청산 `exempt`)가 아니면 `toss_us_extended_session_manual_only` 로 수동 카드에 떨군다
(재검증·브로커 호출 없음). 자동 경로의 송신 직전 훅(`ApprovalWindowPreSendGate`,
`require_regular_evidence`)도 그 순간 창이 판정한 세션이 `regular` 가 아니면
`toss_us_auto_regular_session_only` 로 거부해, 정규장→애프터 전환 중 송신을 막는다. #1248 실측: 프리 접수 정수 LIMIT DAY 는 정규장·애프터를 거쳐 08:50 KST 에 취소된다.

- **모듈**: `app/services/order_proposals/approval_window.py`
  (`_resolve_toss_us_session`, `apply_toss_us_extended_order_shape`),
  읽기 `trading_policy_service.toss_live_us_approval_sessions` — 읽기 실패는
  정규장 전용으로 fail-closed
- 🔴 **정규장 밖은 정수 수량 LIMIT 만**: rung `notional`(금액 주문 = 토스
  `orderAmount`)·소수/비양수 수량·지정가 부재는 `DEFER_SESSION_CLOSED` +
  `toss_us_extended_session_refused:<사유>` 로 거부된다. 판정은
  `evaluate_approval_window_boundary(rungs=...)` 안에 있고 모든 운영 게이트(카드·
  일괄 요약·단건/일괄/손절 콜백·reconfirm·redispatch·revalidation rung 게이트·
  transport hook)가 rungs 를 넘긴다(누락 시 정적 테스트 실패). **모두 브로커
  preview/submit 이전**이며, 거부 멤버 하나가 일괄 승인 전체를 nonce 소비 전에 막는다.
  보호 청산(`exit_intent`)은 기본 키에서 기존 validity-only 면제 그대로(캘린더 I/O
  없음)이고, pre/post 를 켜면 토스 세션을 조회해(fail-open) 조회 뒤의 시각으로
  세션을 판정하고 pre/post 중에는 같은 형태 규칙을 적용하며, 통과한 면제도 현재
  토스 세션 종료 시각까지만 유효해 전송 직전 재표본에서 세션 전환이 fail-closed 된다. `toss_preview_order` 는 이 형태들을 로컬에서
  통과시키지만 실주문은 정규장 밖 422 — **preview 통과 ≠ 접수 가능**
- 🔴 KIS US·KR·crypto 는 이 키를 읽지 않는다. 키 값이 바뀌면 stamp 가 바뀌어 이전
  값으로 발송된 카드는 승인 시 fail-closed
- **DAY 만료 기록**: pre/post 결정의 `session_evidence.day_expiry` 와 발송 카드의
  `source_asof.approval_window_day_expiry`. pre 접수는 다음 토스 정규장 종료(토스
  문서 근거, `measured=false`), post 접수는 `expected_expiry_at=null`(미측정).
  KR 키 `order.day_expiry_kst` 에서 유도하지 않는다. 실측 카드(#908/#1032)가
  채운다
- **금지**: 이 PR 은 키를 켜지 않는다. 스케줄러·자동 플립 없음
- **런북**: `docs/runbooks/order-proposals.md` §Approval-window defense in depth

### 자동승인 경로의 승인창 차단 기록 (hk 6062, 설계 `docs/design/6038-sell-proposal-clock.md` §3.1.1)

`dispatch_proposal` 의 자동승인 분기가 승인창을 평가해 막히면(`DEFER_SESSION_CLOSED`·`NO_EXECUTABLE_WINDOW`·`CALENDAR_UNKNOWN`·`INVALID_VALID_UNTIL`·`EXPIRED`), 수동 경로(`send_proposal_for_approval`)와 **같은 헬퍼** `_record_approval_window_block` 으로 `approval_dispatch_state='failed'` + `approval_dispatch_failure_code='<CODE>/<detail>'` 를 원장에 먼저 기록한다. 새 `attempt_id` 하나를 start/finish 가 공유하는 같은 fence 이고, `EXPIRED` 일 때만 이어서 `expire_mutable_rungs_if_needed` 를 부른 뒤 커밋한다. 전에는 이 분기가 아무것도 기록하지 않아 장외에 만든 제안이 NULL·코드 없음으로 `valid_until` 까지 남았다. retro `block_reason`(hk 5610)은 이 기록을 그대로 읽는다.

🔴 이 분기는 기록만 더한다: nonce·카드·브로커 호출·재검증·자동 제출을 추가하지 않고, advisory lock·커밋 순서와 허용 창의 동작은 바뀌지 않는다. 같은 기록을 읽는 재확인·자동 제출 레버(hk 6063)는 별도 티켓이며 이 변경에 없다. 배포는 설계 세션이 R6의 운영 권한과 배포 검증에 따라 수행한다. 테스트: `tests/services/order_proposals/test_dispatch_auto_window_record.py`(DB 없음, 다섯 코드·트랩), `test_dispatch.py::test_auto_dispatch_*`(CI DB).

### 전략 슬리브 — 실계좌 안의 전략별 예산·손실 한도 (ROB-1470)

기존 실계좌(KIS·Toss·Upbit) 안에서 ROB-1458 규칙별 카나리의 돈과 결과를 **DB 에서** 분리한다.
새 계좌 없음. 🔴 **모든 금액은 운영자가 정한다** — 코드·정책·문서 예시에 금액 없음(자리표시자만).

- **모델**: `app/models/strategy_sleeves.py` — `review.strategy_sleeves`(불변 정체성: 규칙·계좌·시장·통화)
  + `review.strategy_sleeve_versions`(append-only: 상태 `shadow|live|paused|stopped`·예산·손실 한도·사유·설정자).
  `review.order_proposals.sleeve_id`(nullable, 기존 흐름은 NULL). 마이그레이션 `20261102_rob1470_sleeves`.
- **서비스**: `app/services/strategy_sleeves/` — `store`(두 테이블의 유일한 writer, 귀속), `book`(순수 FIFO·P&L·사용액),
  `gate`(순수 판정), `dispatch_gate`(dispatch 배선), `report`, `marks`(DB 일봉 종가). **CLI**: `scripts/strategy_sleeves.py`.
- **런북**: `docs/runbooks/strategy-sleeves.md`
- 🔴 **게이트**: 태그된 제안은 `dispatch_proposal` 에서 revalidation(브로커 호출) **이전**에, 트랜잭션 끝까지 잡는 슬리브
  advisory lock 아래 판정된다. live 아님·손실 ≥ 한도(→ `stopped` 버전 append, actor `system:sleeve_loss_gate`)·P&L 미측정·
  매수 사용액+주문 > 예산·사용액 미측정·판독 실패는 전부 **사람 승인 카드**로 강등되고 카드에 사유 코드가 남는다
  (`sleeve_*`, `auto_approve_audit` 어휘). 거절이 아니라 강등이다. 🔴 `sleeve_id IS NULL` 제안은 이 분기에 들어가지 않는다 —
  태그 없는 주문 동작은 바이트 동일. 이 게이트를 revalidation 뒤로 옮기거나 미측정을 0 으로 취급하지 마라.
- 🔴 **DB 가드**: 두 테이블 UPDATE/DELETE/TRUNCATE 거부, 버전은 직전+1 만, `sleeve_id` 는 INSERT 때만(같은 계좌·시장 슬리브)
  설정되고 이후 변경 거부. 제안 트리거는 함수 호출 없는 WHEN 이라 태그 없는 쓰기는 트리거 코드를 실행하지 않는다.
  downgrade 는 슬리브나 태그된 제안이 있으면 거부. 이 트리거를 완화하지 마라.
- **귀속**: fill 은 `execution_ledger_in_effect()` + authoritative 소스만, 슬리브 자기 rung 의 브로커 주문번호·side·종목·통화,
  제안 생성 이후, KIS 는 rung 자기 주문의 거래일만(그 날짜는 rung 의 idempotency key·correlation id **와** 주문번호가 일치하는 송신 원장 행에서 — 주문번호만으로는 정하지 않는다. 날짜를 못 정하면 체결을 붙이지 않고 P&L 미측정). websocket 행은 reconcile 전까지 P&L 에 안 들어가지만
  열린 주문으로 사용액에는 남는다. 사용액 = 보유 원가 + 열린 매수 주문 + 원장 미기록 체결.
- **사전등록 (ROB-1468)**: 버전에 `prereg_metric`·`prereg_min_effect_pct`(예산 대비 %)·`prereg_horizon_sessions`(H)·
  `prereg_max_duration_days` — 값은 운영자만. `live` 버전은 넷 다 필요(DB CHECK), 한 번 live 였던 슬리브의 사전등록은
  변경 거부(store + 트리거) — 바꾸려면 새 슬리브(새 epoch).
- **리포트 통계**: 표본 = 에피소드 1개(신호 = 제안 lineage root 의 rung·래더·리비전·부분체결; 같은 종목 보유 중에 낸
  후속 신호 — 물타기·후속 래더·청산 — 는 첫 신호의 에피소드에 합류, flat 에서 낸 신호는 새 에피소드). 첫 신호 후 H 번째
  완성 종가로 MTM 한 비용 차감 결과 ÷ 에피소드 시작 시점 예산. 미체결은 결과 0 으로 코호트에 남고, H 종가 없음은
  `unmeasured`(0 으로 평균 금지).
  비교 기준선은 auto_trader 에 없어 `baseline=not_recorded`, D 는 비움. 통화별 합계만. 🔴 안전 상태(손실 한도·예산·정지)와
  통계 판정은 별개 필드이고 판정은 "통과"를 내지 않는다(`final_date_reached` = 사전등록 대비 채점 대상).
- **키움 모의 조합 (hk 5637, 3795 T1m-b)**: sleeve 계좌 조합에 `kiwoom_mock`/`equity_kr` 하나를 모의 전용으로 더했다(DB CHECK `ck_strategy_sleeves_account_market`, `SLEEVE_ACCOUNT_MARKETS`, `create_sleeve` 검사, `LEDGER_IDENTITY["kiwoom_mock"] = ("kiwoom","mock")`, 마이그레이션 `20261120_hk5637_sleeve_kiwoom` — 추가형, 새 객체 없음, downgrade는 `kiwoom_mock` sleeve가 있으면 거부). 키움 실계좌·다른 모의 계좌 조합은 없고 live 조합·게이트는 불변이다. 사용액·손익은 T1m-a의 키움 체결 귀속(계좌·거래일·주문번호·rung 키)으로만 측정되고 모호하면 미측정이다. hk 5421 이 같은 방식으로 `kiwoom_mock_us`/`equity_us` 조합을 더했다(마이그레이션 `20261129_hk5421_sleeve_kiwoom_us`, 추가형, 같은 마이그레이션이 `review.kiwoom_mock_sleeve_sends` 도 만든다, downgrade는 그 sleeve나 송신 기록이 있으면 거부, `LEDGER_IDENTITY["kiwoom_mock_us"] = ("kiwoom","mock")` — sleeve 통화 USD와 자기 계좌 place 행이 KR 체결을 걸러 낸다). US 체결은 아직 부킹되지 않으므로(hk 4754 `deferred_fill_booking`) US sleeve의 매도는 아래 공유 계좌 검사에서 보유 미증명으로 거부된다.
- 직접 주문 도구는 슬리브를 받지 않는다(슬리브 주문은 제안 경로만). 스케줄러 연결 없음. ROB-1460 exit plan 연결은 #2266 머지 후 후속.

### 위임장 모델 — 조항·승인·활성화 프로필·분할 계획 (hk 3795 T1, hk 5528)

설계 정본 `docs/design/3795-mandate.md`. T1은 **데이터 모델과 유일 writer만**이다. 주문·승인 게이트·분류기·스케줄러·env는 바뀌지 않고, 계획 결속 자동승인(T5)과 활성화는 별도 승인이다(하드룰 4).

- **테이블**: `review.mandate_{approval_requests,approvals,terms,activation_profiles,plans,plan_tranches,plan_events,symbol_reservations,symbol_reservation_releases}` + `order_proposals.mandate_plan_id`/`mandate_tranche_index`(nullable, INSERT 때만 설정). 마이그레이션 `20261120_hk5528_mandate`. 🔴 아홉 테이블 모두 UPDATE·DELETE·TRUNCATE 거부(모든 역할), at_app 은 SELECT·INSERT 만(하드룰 18), downgrade 는 행이 있으면 거부. 새 열이 NULL 인 제안 쓰기는 트리거 코드를 실행하지 않는다(WHEN 에 함수 호출 없음).
- **코드**: `app/services/mandate/` — `vocabulary`(닫힌 어휘·전이표, 마이그레이션이 같은 표를 리터럴로 복사하고 테스트가 일치를 고정) · `fold`(`fold_plan_events`/`apply_event`: 계획 상태는 이벤트 스트림 전체의 fold 이고 마지막 이벤트 이름이 아니다) · `invariants`(I2·I3·I4·I5·I6·I7·I15·I17 순수 함수) · `hashing`(조항·프로필 내용 해시, 십진·시각·집합 정규화) · `locks`(L1 종목 → L2 바구니 → L3 sleeve) · `store`(유일 writer). 주문·브로커 모듈 import 없음(`tests/services/mandate/test_static_boundary.py`).
- **바구니·영역**: 바구니의 정체성은 (영역, `basket_key`), 영역은 계좌 모드에서 정해진다(`kis_live`·`toss_live`=live, `kiwoom_mock`=mock). 그 밖의 계좌 모드(Upbit·KIS mock 등)는 영역이 없어 거부한다. 같은 이름이라도 영역이 다르면 다른 바구니이고 종목 예약도 영역별이다.
- **승인 기록(I21)**: 조항·프로필 행은 내용 해시가 같은 `approved` 승인 기록 없이는 INSERT 되지 않는다(트리거). 승인 요청의 `content_sha256`을 DB 열에서 다시 계산한 값과 대조한다. 운영자 principal 대조(`MANDATE_APPROVER_TELEGRAM_USER_IDS`)와 nonce 소비는 콜백(T3b)의 몫이고 store 는 `principal` 의 형식(정확한 십진 문자열, ≤2^52−1)만 검증한다.
- **계획 등록**: 종목 lock(L1) → 바구니 lock(L2) → sleeve lock(L3) 뒤에 I1(영역 안 종목당 미해제 계획 1개, 예약 INSERT 트리거도 같은 lock 을 스스로 잡는다)·I2·I3·I4(계획 금액 기준, §3.8)·I17·열린 `loss_cut` 제안 거부(`mandate_open_loss_cut`, 실계좌 영역만)·회차 금액이 등록 시점 1주 값 이상인지를 판정한다. 계좌 참조(`account_ref`)와 보유 범위 참조(`scope_account_refs`)와 1주 값은 호출자가 읽어 넘기는 값이다(store 는 브로커를 읽지 않는다).
- **이벤트 트리거(I7·I9·I16·I19·I24)**: `seq` 는 직전+1, 권한 상태 전이표·회차 순서·회차당 열린 제안 1개를 DB 가 강제한다. 권한 상태가 `approved`/`active` 가 아닌 계획에는 전송 fence(`tranche_send_fenced`)가 INSERT 되지 않고, `released` 는 `orders_settled` → `holdings_disposed` 뒤 닫히지 않은 fence 0일 때만, 그리고 그 INSERT 가 같은 트랜잭션에서 예약 해제 행을 쓴다. fence 영역 lock(F1~F4)·권한 행·mutex·자동 fence 의 최신 프로필 트리거는 T4c/T5 몫이다.
- **sleeve 규칙 id**: `at3795.basket1_value_split_entry`(KR·US)를 `CANARY_RULES`에 더했다. metric·horizon 은 참고 문구이고 구속력 있는 사전등록은 sleeve 버전마다 운영자가 정한다.
- **운영자 CLI (hk 5638 T2)**: `scripts/mandate.py`는 `request-terms`·`request-profile`(승인 요청 스냅샷)·`register-plan`(계획 등록)·`event`(운영자 계획 이벤트)·`status`(읽기)만 노출한다. 쓰기는 `--commit`에서만 일어나고 미리보기는 같은 저장소 검사를 돌린 뒤 롤백한다. actor는 `operator:<이름>`이어야 하며 `system:` 등은 DB 접근 전에 거부한다. `event`의 목록은 `suspended`·`resumed`·`retired`·`tranche_closed_partial`·`thesis_broken`·`thesis_evidence_refreshed`·`holdings_disposed`(`kept_outside_basket`만)뿐이다. `approved`·`rejected`·fence·체결·`released`는 이 CLI에 없다. `resume_target`·1차 `first_fill_*`·`thesis_seq`는 상태에서 정하고 운영자가 입력하지 않는다. `thesis_broken`·`thesis_evidence_refreshed`는 `--retrospective-id`·`--approval-issue-id`가 필수다(§5.2 증거 순서). 편입 보유 증거와 계좌 참조는 운영자 입력이며 CLI는 브로커를 읽지 않는다. 승인 기록은 만들지 않는다(T3b). 명령·플래그는 `docs/runbooks/mandate-cli.md`이며 테스트가 실제 argparse와 대조한다.
- **아침 묶음 승인 카드 (hk 5648 T3a)**: 테이블 둘 `review.mandate_plan_batches`(바구니 × 대상 거래일당 1개, 승인 마감 = 대상 세션 개장·만료 = 종료)와 `review.mandate_plan_batch_members`(카드 발급 1회당 1행, 카드 1은 배치와 같은 트랜잭션에서만, 재발송은 다음 `card_no`·새 nonce digest·같은 스냅샷)는 모든 역할에 UPDATE·DELETE·TRUNCATE 거부이고 at_app은 SELECT·INSERT만이다(마이그레이션 `20261120_hk5648_mandate_batches`, 추가형). 🔴 I22는 `UNIQUE(realm, basket_key, target_session)`과 배치 INSERT 트리거(바구니 lock L2 아래에서 앞 배치가 열려 있으면 — 만료 전이고 응답 없는 계획이 있으면 — 거부)가 지킨다. 응답은 `batch_member_id`를 단 계획 이벤트 하나이고(검사를 통과한 같은 INSERT에서 DB가 불변 카드 참조 `answered_batch_member_id`를 채우며, 응답 여부·배치 닫힘·재발급·새 resume 하한은 이 참조만 읽는다. 쓰는 쪽은 이 값을 지정할 수 없고 T1 시절 행은 NULL로 남아 응답이 아니다. 배치의 최초 멤버는 DB가 강제하는 생성 트랜잭션 식별자로, 조항·배치 만료는 잠금 뒤 DB 시각으로 다시 확인한다) `mandate_plan_events`의 새 트리거가 가장 새 카드·만료 전·계획당 응답 1개(advisory lock으로 직렬화)·카드 종류와 이벤트(신규 `approved`/`rejected`, 재승인 `terms_rebound`/`retired`)·카드의 조항이 sleeve의 live 조항·효력 세션(마감 전 = 대상 세션, 마감 뒤 = 그 뒤)을 어느 writer에게든 강제한다. 응답 이벤트가 nonce를 소비한다(nonce는 카드 버튼 안에만 있고 DB에는 digest뿐, 출력에도 없다).
  콜백 `mpb`(`mpb:<a|r>:<카드 id base36>:<nonce 22자>`)는 기존 주문 승인 콜백·W5 inbox를 거치지 않는 새 경로다: 라우터가 `mpb:` 접두로만 `app/services/mandate/batch_callback.py`로 보내고 나머지 업데이트는 이전과 같다. 🔴 정적 테스트의 범위는 둘이다: 패키지 전체(`app/services/mandate/`)는 주문 송신·승인·브로커·MCP 모듈 폐쇄 검사(`store.py`가 `order_proposals.state_machine`의 상수를 import하는 것은 허용), 새 batch 모듈과 `scripts/mandate_batch.py`는 `app.services.order_proposals` 전체를 import하지 않는다. 계획 이벤트만 store(`append_plan_event`)로 쓴다. 검사 순서: 허용 chat → 데이터 형식 → 운영자 principal(`MANDATE_APPROVER_TELEGRAM_USER_IDS`, **기본 빈 값 = 아무도 승인 불가**, 항목 하나라도 형식이 틀리면 전체가 빈 값, 목록에 없는 발신자는 DB를 열기 전에 거부되고 행도 nonce 소비도 없다) → nonce digest·카드 최신 여부·만료·이미 응답함·계획/조항 해시·live 조항 여부. 발송 CLI `scripts/mandate_batch.py`(`create`/`resend`/`status`, 기본 dry-run, `--commit`이면 행 커밋 뒤 발송, 발송 실패는 종료 코드 2)와 런북 `docs/runbooks/mandate-batch-card.md`. 스케줄러·주문·게이트 완화 없음. 설계 정본 `docs/design/3795-mandate.md` §5.1·§3.5, 테스트 `tests/services/mandate/test_batch_*.py`·`test_batches_db.py`(CI).
- **매도 1호가 소스 (hk 5652 T4d)**: `app/services/order_proposals/mandate_quote.py`가 계획 결속 제안의 근접가(§4.1 조건 6)가 쓰는 venue 매도 1호가를 읽는 유일한 곳이다(읽기 전용: KIS 호가·현재가 읽기만 부르고 주문·원장·승인 모듈을 import 하지 않는다 — 정적 테스트). 소스가 있는 (계좌 모드, 시장)은 `kiwoom_mock`/`equity_kr`(KRX 호가, 키움 모의는 KRX 전용)와 `kis_live`/`equity_kr`(주문 경로 `_domestic_exchange_route`와 같은 규칙: NXT 적격이면 통합 호가, 아니면 KRX 호가, 라우트를 못 정하면 ask 없음)뿐이다. Toss·US·crypto는 소스가 없어 ask가 없고 **대체가 없다** — `current_price`, Toss의 KIS 현재가 폴백(F7), 다른 venue의 호가를 ask 자리에 쓰지 않는다(`mandate_ask_unavailable`). 레포 Toss 클라이언트에 호가 엔드포인트가 없어 Toss 소스는 검증된 API가 생길 때까지 추가하지 않는다. 계획 결속 제안의 **생성 허용 계좌**는 여전히 `kiwoom_mock`뿐이라 `kis_live` 소스는 E1 측정(probe)에만 쓰인다. 최우선 매도 호가는 가격·수량이 양의 유한값인 가장 낮은 매도 레벨이고, 점유된 레벨(가격 또는 수량이 비어 있지 않거나 0이 아닌 레벨)의 가격이 무효이거나 수량이 판독 불가·음수이면 더 깊은 레벨을 승격하지 않고 `invalid_level`로 ask 없음이다. 매도 호가가 없거나 최우선 매수 호가가 그 이상(locked·crossed)이어도 ask 없음이다. **관측 시각은 브로커의 호가 시각이다**(`aspr_acpt_hour` + 브로커 날짜, 날짜가 없으면 응답 KST 날짜이고 응답보다 앞서면 전날). 방금 도착했지만 1분 전에 찍힌 호가는 1분 묵은 호가로 보인다. 시각이 없거나 해석 불가이거나 응답보다 2초 넘게 앞서면 `no_book_time`으로 ask 없음이다. 신선도 5초(`proposal_gate.ASK_MAX_AGE`, 시험 값 Q10)는 사용 시점의 `check_near_ask`가 판정하며, 판정 시각은 읽기가 끝난 시각 이후로 고정한다(`ask_check_time`) — 읽기 전에 잡은 `now`가 방금 읽은 호가를 미래 관측으로 보이게 하지 않는다. 지정가 상한의 호가 단위는 ask×(1+N bp) 가격대의 KRX 주식 호가 단위다(종목 분류가 없으면 주식 표 유지). 제안 **생성**(`create_proposal`)의 ask는 이 소스에서 오고, dispatch의 `mandate_market_reader` 기본값은 여전히 비어 있어 fail-closed다(그 입력이 쓰는 신선한 preview 가격·전역 누계는 T5 몫이라 이 PR이 채우지 않는다). 모든 읽기는 닫힌 어휘 `QuoteReadRecord`(불투명 `observation_id`·요청·응답 완료 시각·읽기 ms·브로커 호가 시각과 그 나이·호가·예외 클래스, 계좌번호·비밀 없음)를 남기고, 호가를 쓸 때마다 같은 `observation_id`를 담은 `QuoteUseRecord`(단계·판정 시각·나이·판정)를 남긴다(생성 경로가 첫 사용처이고 fence/전송 직전 경계는 같은 `record_quote_use`로 잇는다 — T4c/T5). 기본은 로그 한 줄이고 `scripts/mandate_ask_probe.py`(수동, 스케줄 없음, 주문 없음, 출력은 레포 밖)는 같은 기록을 JSONL로 쌓으며 기록이 유실되거나 0건이면 0이 아닌 코드로 끝난다(서비스 안의 sink는 fail-open). 테스트: `tests/services/order_proposals/test_mandate_quote.py`·`test_mandate_ask_probe.py`.
- **체결 투영 CLI (hk 5650 T4b)**: `scripts/mandate_projection.py`(규칙 `app/services/mandate/projection_rules.py`, 읽기·쓰기 `projection.py`)는 원장의 authoritative 체결과 계획에 결속된 제안의 rung 상태를 읽어 `tranche_filled`·`tranche_partially_filled`·`tranche_unfilled`(§3.2 "회차 기준값": 누계 95% 이상, 또는 체결이 있고 잔여가 제안 지정가 기준 1주 값 미만이면 완료), `first_tranche_settled`·`exhausted`·`closed`·`orders_settled`·`holdings_disposed`·`released`를 `system:mandate_projection`으로 T1 store(`append_plan_event`)를 통해서만 추가한다. 기본은 미리보기(같은 판정·검사 뒤 롤백)이고 `--commit`일 때만 계획마다 한 트랜잭션으로 쓴다. 🔴 원장·주문 표에 쓰지 않고 브로커·주문 모듈을 import하지 않는다(정적 테스트). 🔴 I10: rung이 체결을 보고해도 authoritative 원장 행이 그 수량을 덮지 않으면(websocket 단독 행 포함) 쓰지 않고(`fill_not_booked`), 열린·불명(`unverified`) rung, 귀속 불명 체결, 주문번호 없이 닫히지 않은 fence는 미전송 증거가 아니다. 🔴 I19: `zero_holdings`는 운영자가 `--holdings`로 넘긴 조회(브로커를 읽지 않는다) 중 `scope_account_refs`의 **모든** 계좌와 참조가 일치하고 마지막 체결보다 늦고 신선한 0 조회만 받는다(범위 계좌가 바뀌었거나 빠지면 쓰지 않는다). `closed`는 `thesis_broken` 뒤 모든 매수 주문 종결과 계획 계좌 0 조회, `exhausted` 계획의 정리는 전 계좌 0 조회 뒤에만, `thesis_broken` 계획은 `closed`·`retired` 없이 정리하지 않는다. 종결 이벤트 뒤 늦게 들어온 체결은 `recorded_fill_mismatch`로 정리를 막는다. 스케줄러 연결 없음. 런북 `docs/runbooks/mandate-projection.md`, 테스트 `tests/services/mandate/test_projection_rules.py`·`test_projection_cli.py`(로컬), `test_projection_db.py`(CI).

- **전송 fence와 손실 매도 가드 (hk 5651 T4c)**: 계획 결속 매수 rung의 브로커 호출은 `app/services/mandate/fence.py`의 **별도 세션 트랜잭션이 `tranche_send_fenced`를 커밋한 뒤에만**, fence 하나에 POST 한 번만 나간다(자동·사람 승인 공통, I24). 판정은 순수 함수 `fence_rules.py`(`send_refusal`/`auto_refusal`)이고 §4.7 차단 코드(`mandate_plan_not_active`·`mandate_tranche_uncertain`·`mandate_account_mismatch`·`mandate_drawdown_frozen`·`mandate_unreadable`…)는 사람이 승인해도 전송하지 않는다. 🔴 fence 영역 lock(`fence_locks.py`)은 F1(동결 범위 advisory, fence 공유·동결 writer 배타) → F2(`review.mandate_basket_authority` 행 `FOR SHARE`, 조항·프로필·sleeve 버전·계획 등록 writer가 같은 트랜잭션에서 `authority_seq + 1`) → F3s(`review.mandate_cap_mutex` sleeve 행, 사람·자동 fence 공통) → F3·F4(자동 fence의 바구니·전역 일 누계, T5)의 순서로만 잡고 호출자 lock(L0~L4)은 잡지 않는다. 권한 행이 없으면 fence는 `mandate_unreadable`로 차단되고 F2 writer의 0행 UPDATE는 실패한다(마이그레이션 `20261120_hk5651_mandate_fence`가 기존 바구니를 백필, 두 표는 금액·권한 값이 없고 DELETE·TRUNCATE와 `+1` 외의 UPDATE는 모든 역할에 거부, at_app은 SELECT·INSERT·UPDATE만). 자동 fence는 트리거 `trg_mandate_plan_events_guard_fence_profile`이 그 계획 sleeve의 최신 프로필·현재 live 조항·만료를 한 번 더 강제한다. 🔴 X26 사람 쪽(Kiwoom mock)의 계약은 보류다: 닫히지 않은 fence 가 있고 rung 에 주문번호가 없으면 projection 은 `FENCE_UNCLOSED` 로 보류하고, 부재를 미전송으로 읽지 않으며, 운영자가 해소한다. Kiwoom 송신 키는 주문 내용·날짜·rung 해시라 시도 소유를 증명하지 못하므로 자동 복구는 이 PR 에 없다 — 시도별 소유자를 Kiwoom 예약·결과에 영속하는 복구는 hk 5722(T5 선행). 🔴 해제(`tranche_send_released`)는 `RELEASE_REASONS`(증명된 미전송·명시적 거절)뿐이고 시간 초과·응답 유실·모호한 응답·프로세스 사망은 fence를 유지한다. POST 직전 재확인은 composite pre-send hook(`order_proposals/mandate_send.py`)이 하며 폐기·정지·동결·계좌 불일치·읽기 실패면 요청 없이 fence를 해제하고, 같은 fence의 두 번째 호출(하위 계층 재시도)은 거부한다. 승인 콜백은 nonce 소비 전에 같은 판정을 한 번 하고(`_mandate_pre_nonce_block`) 거부하면 nonce를 남긴다. 실제 송신 계좌 참조는 설정(`kiwoom_mock_account_no`·`kis_account_no`·`toss_api_account_seq`)에서 `account_ref.derive_account_ref`(SECRET_KEY 키드 digest)로 계산하며 계산할 수 없으면 차단이고 호출자의 `broker_account_id`는 입력이 아니다. `MANDATE_PLAN_PROPOSAL_ACCOUNT_MODES`는 기본값이 빈 값이고 T4c 는 `kiwoom_mock` 만 받는다 — `kis_live`·`toss_live` 는 목록에 있어도 거부된다(KIS·Toss 의 typed 송신 증거와 호가 provenance 가 필요한 live 개방은 후속 hk 5696, 설계 §8 T4c 행 주석). 실계좌 영역의 `mandate_auto_dispatch_active` 가드(§4.6 배포 순서 (1))는 그때를 위한 것이다. 🔴 I14: 실계좌 영역(live)에 미해제 계획 예약이 있는 시장·종목의 `loss_cut`은 **계좌와 무관하게** 그 계획의 `thesis_broken`(또는 그것을 가리키는 `thesis_evidence_refreshed`) `evidence`에 같은 회고 id·승인 이슈 id가 있어야 한다. 증명: 이벤트 writer(`store.append_plan_event`)가 인용한 회고가 자기 스냅샷에 존재하고 `trigger_type='thesis_change'`이며 계획 시장과 같은 `instrument_type` 의 같은 종목일 때만(`stop_loss` 회고는 일반 손절 검증을 통과해도 여기서는 거부; 읽기 시점에도 같은 두 사실을 `store.retrospective_defect`로 다시 판정) `thesis_broken`/`thesis_evidence_refreshed` 를 쓰고 `evidence.retrospective_verified=true` 를 직접 적는다(호출자는 이 키를 보낼 수 없다, 증거 키 CHECK 는 migration hk5651 이 넓힌다). 이 키가 없는 이벤트(옛 writer)는 자격이 없고 운영자가 검증된 refresh 를 append 해야 한다. 판정 지점은 제안 생성(live 종목 lock 아래, `OrderProposalsService.mandate_loss_cut_refusal`), 승인 콜백의 nonce 소비 전, 브로커 호출 직전 hook이고 읽지 못하면 거부한다. 거부만 더하며 계획이 없는 종목은 변경 전과 같다. `buy_freeze_state`는 hk 4900 구현 전까지 항상 frozen인 단일 reader(`buy_freeze.py`)다. 자동 경로의 스위치·두 누계·비계획 예약은 T5이며 T4c의 `revalidate_and_submit`은 계획 결속 자동 경로에 `approval_required`(`mandate_switch_off`)를 돌려준다. 테스트 `test_fence_rules.py`·`test_fence_unit.py`·`test_fence_migration_shape.py`·`test_loss_guard_unit.py`·`order_proposals/test_mandate_send_boundary.py`(로컬), `test_fence_db.py`·`test_loss_guard_db.py`(CI).

### Daily strategy forward shadow (ROB-1473 phases 1–2)

`scripts/paper_forward/run.py` → `research/paper_forward/` records hypothetical
B3/US-composite episodes in immutable per-market daily JSON files outside git.
Research replay and forward share `research/strategy_evidence/decision_rules.py`.
No broker/DB/credentials/orders; paper-account and sleeve wiring are later phases.
E is fixed per episode (B3 3u, US 1.5u); missing bars/intent evidence/control limits
are `unverified`, never zero. H uses the independent 24/7 or XNYS calendar.
The normalized intent feed preserves research signal definitions, and the universe
is frozen from its research price manifest. `deploy/dagu/paper-forward.yaml` is
PROPOSAL only, unregistered. Details: `docs/runbooks/paper-forward.md`.
The normalized feed requires an inclusive `covers_from` entry-session bound and
`complete_through`; coverage must span the whole uncommitted interval. Unverified
runs defer new signals without consuming keys and publish reports only. A separate
immutable epoch marker pins the initial date, so corrected input can retry the
same asof or a later catch-up without losing the first interval.
Bar gaps block collection only along new signal paths and existing active or
still-maturing episodes. Unused missing-universe members remain in `data_gaps`
without blocking a commit; `blocking_data_gaps` records the required missing bars.

### Upbit KRW shadow 규칙 id (hk 5852 T9a)

`CANARY_RULES`에 `at5852.upbit_krw_trend_shadow`(§4.1 추세)와 `at5852.upbit_krw_pullback_shadow`(§4.2 눌림목)를 추가했다. 둘 다 `crypto` 전용이다. 이 id는 팔의 계열 표지일 뿐이며 metric·horizon 문구는 참고용이다. 구속력 있는 사전등록(4필드)은 sleeve 버전마다 운영자가 정한다. 4885 live id와는 별개다. 팔 4개의 sleeve와 shadow 위임장 4개의 생성·확인 절차는 `docs/runbooks/upbit-krw-shadow-sleeves.md`이며 운영자가 미리보기 후 `--commit`으로 실행한다. 이 절차는 live 상태·live 위임장·주문·스케줄을 만들지 않는다. 테스트: `tests/services/strategy_sleeves/test_upbit_krw_shadow_rules.py`, `tests/scripts/test_upbit_krw_shadow_runbook.py`.

4885 Upbit 롱 전용 TSMOM live sleeve 규칙 id는 `trend.upbit_long_tsmom_v1`이며 `crypto` 전용이다. primary metric(에피소드 결과 vs 현금)과 30세션 horizon은 참고 문구이고, 구속력 있는 사전등록은 sleeve 버전마다 운영자가 정한다.

### Kiwoom 모의 한 계좌를 여러 전략이 나눠 쓰기 (hk 5421)

운영자는 모의 계좌를 더 만들 수 없다(hk 5421 댓글 11-19). 그래서 키움 모의 계좌 하나(KR, 그리고 별도의 US 계좌)를 여러 전략이 함께 쓴다. 전략은 sleeve(ROB-1470)이고, 예산·주문·체결 귀속은 기존 sleeve 장부와 키움 귀속 사슬(신호 원장·`order_send_intents`·`kiwoom_mock_order_ledger`·hk 5529 체결 귀속)을 그대로 쓴다. 이 절이 더한 것은 송신 경계의 두 가지뿐이다. 순수 판정은 `app/services/strategy_sleeves/shared_account.py`, 배선은 `app/services/kiwoom_mock_place.py`.

- **계좌 잠금**: 확정 place 는 신호 행을 커밋한 뒤, preflight(계좌 현금·보유 읽기)부터 공유 계좌 검사·예약·sleeve 송신 기록·POST·원장 행까지를 계좌별 advisory lock(`KiwoomMockPlaceRecorder.account_exclusive`, 키 `review.kiwoom_mock_account:<account_mode>`, 자기 세션의 트랜잭션 잠금) 아래에서 한다. 대기자는 `pg_try_advisory_xact_lock` 을 짧은 세션으로 시도하고 연결을 돌려준 뒤 백오프(0.05→0.5초)로 다시 시도하므로 대기 중 풀 연결을 잡지 않는다. 30초 안에 얻지 못하면 `account_lock_unavailable` 로 계좌를 읽기 전에 거부한다. 공유 상태(현금·보유·미체결)를 바꾸는 단계만 직렬화되고 귀속 해석·신호 기록은 잠금 밖이다. 다음 place 는 앞 주문이 반영된 현금을 읽으므로 두 전략의 동시 매수가 같은 현금을 함께 쓰지 못한다. 🔴 US 표면은 계좌 읽기가 없어(UsPlacePreflight) 잠금이 송신만 직렬화하고 현금은 브로커가 판정한다. 브로커 현금 읽기가 접수 직후 갱신된다는 것은 실측하지 않았다 [unverified].
- 🔴 **sleeve 송신 기록 (`review.kiwoom_mock_sleeve_sends`)**: sleeve 주문은 예약 직후·POST 전에 잠금 아래에서 (계좌, sleeve, rung, `client_order_id`, 종목, 방향, 수량, 가격) 한 행을 자기 세션으로 커밋한다(insert-only, UPDATE·DELETE·TRUNCATE 는 모든 역할 거부, FK 없음 — 승인 트랜잭션이 rung 행을 잡고 있을 수 있다, `at_app` SELECT·INSERT). 기록에 실패하면 예약을 풀고 보내지 않는다(`sleeve_send_unrecorded`). 공유 계좌 검사는 sleeve 의 rung 상태 위에 각 송신의 자기 증거를 덮어쓴다: 같은 키의 place 원장 행 상태(accepted/pending→미체결, partial, filled, expired/cancelled→종결, rejected), 원장 행이 없고 예약이 남아 있으면 결과 불명, 원장 행도 예약도 없으면 미전송으로 풀린 것. 그래서 승인 트랜잭션이 rung 상태를 아직 커밋하지 않았거나 롤백한 송신, 원장에서 만료된 DAY 주문이 모두 커밋된 증거로 잰다. 키는 송신 기록과 rung 의 `idempotency_key` 두 곳에서 모은다.
- **매도 수량은 자기 것만**: sleeve 가 붙은 매도는 그 sleeve 의 그 종목 귀속 보유(귀속 매수 − 귀속 매도) − 자기 미체결 매도 잔량을 넘지 못한다(`exit_exceeds_sleeve_quantity`). 지금 보내는 rung 은 미체결에서 뺀다. 같은 종목을 다른 sleeve 가 들고 있어도 그 수량에 닿지 않는다. sleeve 가 없는 매도는 계좌의 어느 sleeve 든 그 종목에 지분(보유·미체결·미증명)이 있으면 거부된다(`symbol_owned_by_sleeve`) — 계좌 보유만으로는 sleeve 밖 몫을 가를 수 없다. sleeve 가 하나도 없는 계좌·종목의 주문은 이전과 같다.
- 🔴 **증명할 수 없으면 거부**: 그 종목에서 어느 sleeve 든 결과 불명 주문(`unverified`), 장부가 아직 부킹하지 않은 체결(rung 보고 수량 > 귀속 수량, 수량 없는 `filled`), rung 에 묶이지 않은 체결, `fill_unproven`, 매수보다 많은 매도가 있거나, sleeve 들의 보유 합이 preflight 가 읽은 브로커 보유보다 크면 그 종목의 모든 sleeve 매도를 `exit_attribution_unproven` 으로 거부한다. 추측하지 않으며, 이런 종목이 계속 필요하면 별도 계좌가 대안이다. sleeve 읽기가 실패하면 `shared_account_unreadable` 이다.
- **US sleeve 매수 거부**: US 체결은 아직 부킹되지 않아(hk 4754) sleeve 가 팔 보유를 증명할 수 없으므로 `kiwoom_mock_us` 의 sleeve 매수는 `sleeve_exit_unsupported`(`reason=us_fills_not_booked`)로 거부한다. US 체결 부킹이 생기면 이 거부를 푼다.
- **가상 예산**: sleeve 매수는 송신 직전에 다시 잰다 — sleeve 가 `live` 가 아니면 `sleeve_not_live`, 사용액(지금 rung 제외) + 이 주문 금액이 예산을 넘으면 `sleeve_budget_exceeded`, 사용액을 잴 수 없으면 `sleeve_used_unmeasured`. dispatch 게이트(카드 강등)는 그대로이고, 이 검사는 그 뒤 같은 sleeve 의 다른 주문이 나간 경우를 막는다. 정지된 sleeve 도 자기 보유는 팔 수 있다. 손실 한도 판정은 dispatch 게이트 몫이다(송신 시점에는 시세를 읽지 않는다).
- **거부 모양**: 전부 예약·POST 전이다. 응답은 닫힌 `error_code`(위 이름들, `sleeve_send_unrecorded`·`sleeve_exit_unsupported` 포함)와 `shared_account` 상세, 이 호출이 만든 신호면 `status="not_submitted"`·`reconcile_required=false` 이고 신호 행은 `shared_account_refused`(`NOT_SENT_REASONS` 에 추가)로 닫힌다. 재생 신호는 기존 규칙대로 미전송을 주장하지 않는다. 제안 경로에서 `_adapt_kiwoom_submit_response` 는 이것을 rung 거절로 기록한다.
- **sleeve rung 송신 키**: sleeve 가 붙은 키움 rung 은 송신 키와 correlation id 의 discriminator 로 `<rung_index>:r<rung id>` 를 쓴다(`sleeve_rung_discriminator`, 제안 경로 `_default_correlation_mint` 와 place 경로가 같은 값). 두 sleeve 가 같은 날 같은 주문을 내도 키가 갈린다. 이전 키(제안 안 rung 번호)의 예약이 남아 있으면 그 rung 은 이미 보냈을 수 있으므로 중복으로 거부한다(`kiwoom_mock_duplicate_order_intent`). sleeve 없는 주문의 키는 바뀌지 않았다.
- **sleeve 전달**: 제안 경로만 sleeve 를 전한다(`_kiwoom_sleeve_kwargs`: 키움 모의 계좌이고 `sleeve_id` 가 있는 제안만 `sleeve_id`·`sleeve_rung_id` 를 넘긴다). MCP 직접 주문 도구는 sleeve 를 받지 않으므로 항상 sleeve 없는 주문이다. 미리보기(`dry_run`)는 잠금·sleeve 읽기를 하지 않는다.
- **불변**: env 게이트·`confirm`·귀속 필수·KRX 전용(KR)·송신 예약·원장 writer·자동승인 어휘(키움은 계속 수동 승인 전용)는 바뀌지 않았다. 주문 경로·스케줄러·게이트 완화는 없다. 같은 신호를 여러 계좌로 나누는 기록은 hk 7314 몫이다.
- **테스트**: `tests/services/strategy_sleeves/test_shared_account.py`(순수 판정: 같은 종목 두 전략, 교차 매도 거부, 미증명, 예산), `tests/services/test_kiwoom_mock_shared_account.py`(place 경로: 교차 매도 거부·sleeve 없는 매도 거부·동시 매수 현금 경합과 잠금 없는 대조군·잠금 실패·US·제안 어댑터), `test_shared_account_db.py`(CI: US 조합 CHECK, 계좌별 sleeve 읽기, 실제 advisory lock 직렬화, 송신 기록 insert-only).

### Kiwoom 모의 제안 집행 (hk 4732/4754 / 3797 T-P5/T-P8)

`order_proposals` 는 Kiwoom mock **place 제안만** 받는다: `('kiwoom_mock','equity_kr')`(KR, hk 4732)와
`('kiwoom_mock_us','equity_us')`(US, hk 4754)가 `_SUBMITTABLE_ACCOUNT_MODE_MARKETS` 에 있다.
`SUPPORTED_TARGET_ACTIONS`(replace/cancel)는 그대로다 — 교체·취소 제안은 kiwoom 계좌에서
생성되지 않는다(구조화된 `unsupported account_mode/market/action` 거부). US 어댑터는
`equity_us`+`order_type='limit'` 만 허용하고 양의 정수 quantity·양의 decimal price 를 요구한다
(KR 어댑터는 정수 quantity/price).

- **세션**: `resolve_submission_session` 의 **명시 분기**가 KR 은 KRX 정규장(09:00–15:30 KST),
  US 는 XNYS 정규장만 허용한다(`exchange_calendars:XKRX:regular_only` / `exchange_calendars:XNYS`).
  NXT·pre/post 연장은 없다 — KIS/Toss 의 `_resolve_kr_session`/`_resolve_toss_us_session` 을
  타지 않고, 창 밖은 `DEFER_SESSION_CLOSED`(또는 `NO_EXECUTABLE_WINDOW`)로 다음 정규장 시각을
  명시한다.
- **수동 승인 전용**: `_VETO_CAPABLE_ACCOUNT_MARKETS`·자동승인 어휘·`auto_approve_audit`
  `account_mode` 열거에 `kiwoom_mock`/`kiwoom_mock_us` 는 없다. 제안 경유 kiwoom 주문은 전부
  사람 승인 카드다(veto 는 브로커 취소 경로가 필요한데 이 경로는 취소를 열지 않는다). 이 집합들은
  테스트로 고정한다.
- **하나의 송신 경계**: 확정 KR/US kiwoom place 시퀀스(귀속 신호 → preflight → 송신 예약 →
  POST → 원장 행 → 신호 결과 표시)는 `app/services/kiwoom_mock_place.py` 의
  `place_kiwoom_mock_order`/`place_kiwoom_mock_us_order` 에 있고, `kiwoom_mock_place_order`/
  `kiwoom_mock_us_place_order` MCP 도구와 제안 어댑터(`revalidation._default_place_order_fn` 의
  두 kiwoom 분기)가 **같은 함수**를 호출한다. MCP 응답은 골든 테스트로 바이트 동일하게 고정된다.
- **귀속·예약은 송신 전**: 제안의 `strategy`/`correlation_id` 가 귀속을 공급한다.
  `strategy` 가 없으면 `attribution_required`, 신호 행 커밋 실패는
  `signal_record_unavailable`, 예약 실패는 `send_intent_unavailable` 이며 셋 다 **송신 0**.
  같은 rung 의 재디스패치는 결정적 `client_order_id`(`kwoomm-`/`kwoomus-`)로 예약 1회·송신 1회다.
- **응답 매핑(닫힌 3분기)**: 브로커 ACK + 주문번호 증명(KR `ord_no`/`order_no`, US 는
  `validate_us_order_id` 통과 주문번호) → rung `resting`(broker_order_id·idempotency key·
  correlation 기록). 명시적 브로커 거절 또는 증명된 미송신 → `rejected`(`error_code` 를 void
  사유로). 그 밖(`acceptance_uncertain`, 주문번호 없는/불량 ACK, ACK 후 원장 기록 실패, 앞선
  결과가 불명인 중복 키)은 `success` 를 지워 `unverified` 로 남기고 절대 종결 처리하지 않는다.
- **pre-send 훅**: 제안 경로의 `ApprovalWindowPreSendGate` 는 예약 직후·POST 직전에 실행되고,
  차단 시 예약을 해제한 뒤 예외를 그대로 올려 창/지연 결과로 수렴시킨다(증명된 미송신).
- **범위 밖**: 이 제안 집행 절이 직접 쓰는 것은 원장·신호·예약이다. `execution_ledger` 체결
  부킹은 별도 대사 경로(hk 4734)가 담당하고 저널·실현손익 투영은 hk 4802 이다. propose 경유
  modify/cancel과 스케줄러 연결은 없다.

## 유지 규약

새 기능·안전 경계·계약을 추가하거나 변경할 때에는 관련 분야 계약을 같은 PR에서 갱신하고, 필요하면 루트 `AGENTS.md`의 최소 하드룰과 「계약 찾아보기」 표도 함께 갱신한다.

### 운영자 워치리스트와 전략 레지스트리 (hk 7454)

결정 정본은 `decision/2026-11-30/at-all-markets-strategy-stack` 이다. 시장 키는
`kr`(정규장·NXT 공유), `upbit`, `binance`, `us_day` 이며 hk 8236부터 정규 US는 `us`다.

- `scripts/watchlist.py add|remove|list|history <market> [symbol]` 에서 add/remove는
  `--actor operator:<name>` 과 `--reason` 이 필요하다. 기본 미리보기이며 `--commit` 에서만
  기록을 추가한다. CLI의 PostgreSQL URL은 기본 `DATABASE_URL` 에서 읽고,
  `--database-url-env` 로 변수 이름을 고를 수 있다. 커밋에는 해당 DB 쓰기 권한이 필요하며 설계 세션이 R6에 따라 실행한다.
  actor는 감사용 식별자이고 DB 권한이 쓰기 경계다. `at_app` 은 워치리스트 읽기만 허용한다.
- 기본 종목 예산은 1,500,000 KRW다. 종목 예산은 0보다 커야 하며 상한은 없다. 시장 총예산
  상한은 없다(hk 8499, decision/2026-12-05/at-upbit-accumulate-by-strategy 항목 1). add는 기존 종목
  설정도 교체한다. 커밋은 시장별로 직렬화한다(같은 시장의 동시 쓰기는 기존처럼 직렬화된다).
  `--allowed-side buy|sell|both` 기본값은 `both` 다. 선택 가격 한계 `--max-buy-price` 와
  `--min-sell-price` 는 거래 시장의 호가 통화로 정확한 십진수다. 주식 add에
  `--one-share-price-krw` 로 최근 1주 가격(미국 주식은 환산값)을 주면 예산 초과를 경고한다.
  주식 커밋에는 이 가격이 필요하고 가격 없는 미리보기는 검증하지 못했다는 경고를 반환한다.
  미국 주식 심볼은 DB 점 구분,
  업비트는 `KRW-BTC` 같은 시장 키, 바이낸스는 `BTCUSDT` 같은 거래소 심볼을 저장한다.
- `public.operator_watchlist_history` 와 `public.strategy_stage_events` 는 UPDATE·DELETE·TRUNCATE를
  거부한다. 현재 워치리스트는 시장·종목별 최신 버전에서 삭제 표시를 제외한다. 현재 레지스트리는
  전략 ID별 최신 이벤트다. 실행 중인 이전 코드 버전을 교체할 때도 새 이벤트를 추가한다.
- `app/services/strategy_registry.py::append_strategy_event` 는 호출자의 READ COMMITTED
  트랜잭션에 전략 ID·코드 SHA·시장·가격/비가격 입력·단계·hk 증거 키·지표를 기록한다.
  backtest 통과는 비용 후 PF ≥ 1.2, 거래 ≥ 100, 평가 묶음 중 절반 이상 통과를 모두 요구한다.
  live_candidate는 이 조건 또는 모의 주문 경로 왕복 성공과 비용 후 기대손익 > 0 이면 된다.
  모의 경로에는 최소 거래 수나 기간이 없다. live 기록은 동일 코드·시장의 후보 기록과
  운영자 결정 증거 키를 요구한다. `at_app` 은 제한된 함수로 비실전 이벤트를 기록한다.
  live 기록 및 live 전략 변경에는 `at_desk_login` 과 `operator_write=True` 를 사용한다
  (보드 승인·일시정지는 아래 hk 8221 함수).
  호출자가 증거의 출처를 확인하며 DB 트리거가 승격 조건을 검증한다. 위임장·실행 게이트·예약
  활성화는 전략별 운영자 결정과 기존 Execution Intent Gateway 계약을 따른다.
- Go runner는 `GET /trading/api/strategy-registry/config?market=kr|upbit|binance|us_day` 에서
  `market`, `market_budget_krw`, `watchlist`, `strategies` 를 읽는다. `market_budget_krw` 는
  그 시장의 활성 종목 예산 합계(`operator_watchlist_current`)이며 정보용이고 상한이 아니다(hk 8499).
  이전 고정값 3,000,000 은 더 이상 쓰이지 않는다. `GET /trading/api/strategy-registry/strategies?market=…` 의
  `budget.market_budget_krw` 도 같은 활성 합계이며, `market` 을 주지 않으면 `null` 이다. 전략 목록은 요청 시장의
  최신 `mock_running`·`live` 만 반환한다. 금액과 가격은 JSON 십진 문자열이다.
  `STRATEGY_REGISTRY_READ_ENABLED=true` 와 `X-Strategy-Registry-Token` 헤더에
  `STRATEGY_REGISTRY_READ_TOKEN` 이 필요하다. 기본 off(404), 토큰 미설정 403, 토큰 오류 401이다.
- 전략 레지스트리 CLI(hk 8223): `scripts/strategy_registry.py` 의 `record-backtest`·`record-mock` 은
  비실전 단계(`backtest_passed`·`mock_running`)만 `append_strategy_event`(at_app) 로 쓴다.
  미리보기가 기본이고 `--commit` 만 쓴다. `--stage` 옵션과 `live` 기록은 없다. 백테스트가 규칙을 통과하지
  못하면 아무것도 쓰지 않는다. `register --commit` 은 대기 단계·예산 열이 없어 아무 행도 쓰지 않는다(결정 A).
  런북 `docs/runbooks/strategy-registry.md`.

### 보드 전략 승인·일시정지 API (hk 8221)

결정 정본은 `decision/2026-12-03/at-live-orders-by-approved-strategy` 와
`decision/2026-12-03/at-strategy-approval-on-board` 다. 이 API는 레지스트리 단계만 기록한다.
주문·E1 게이트·계좌 kill·상한은 바꾸지 않는다.

- **읽기**: `GET /trading/api/strategy-registry/strategies[?market=]` 는 config 경로와 같은
  `STRATEGY_REGISTRY_READ_ENABLED`·`X-Strategy-Registry-Token` 게이트를 쓴다. 전략마다 최신 단계,
  코드 SHA, 시장, 입력, `budget`, `history`(단계 이벤트 전부, 최신순, 지표·증거 키 포함)를 준다.
  레지스트리는 전략별 금액을 저장하지 않으므로 `budget` 은 공통 시장 예산과 기본 종목 예산이다.
- **쓰기**: `POST /trading/api/strategy-registry/strategies/{strategy_id}/approve|pause`,
  본문은 `request_id`·`code_sha`·`market` 뿐이다. 게이트 순서는 설정(`STRATEGY_APPROVAL_ENABLED`
  정확히 `true`, `STRATEGY_APPROVAL_TOKEN`, `STRATEGY_APPROVAL_OPERATOR_EMAILS` 쉼표 구분; 하나라도
  없거나 승인 토큰이 읽기 토큰과 같거나 유효한 이메일이 하나도 없으면 403) → `X-Strategy-Approval-Token`(401) → `X-Operator-Email` 정확 일치(대소문자 구분,
  헤더 하나만, 아니면 403)이며 모두 DB 세션 전이다. 읽기 토큰과 세션 쿠키는 대체가 아니다.
  이메일 헤더는 승인 토큰을 가진 보드가 Cloudflare Access 로 검증한 값이다.
- **전이는 둘뿐이다**: `live_candidate → live`(approve), `live → paused`(pause). 최신 이벤트의
  코드 SHA가 같아야 한다. approve 는 후보의 시장 집합이 정확히 그 시장 하나일 때만 된다(여러
  시장의 후보는 시장별로 등록한다). pause 는 그 시장이 들어 있으면 전략 전체를 멈춘다.
  재개는 새 `live_candidate` 이벤트 뒤의 새 승인이다. `paused` 는 config 응답에 나오지 않는다.
- **거부**: 404 `strategy_not_found`, 409 `not_live_candidate`·`not_live`·`code_sha_mismatch`·
  `market_mismatch`·`request_id_conflict`, 503 `approval_role_not_provisioned`. 쓰기 0이다.
- **기록**: `review.strategy_approvals` 는 모든 역할의 UPDATE·DELETE·TRUNCATE를 거부한다. 승인 행과
  증거 키가 `strategy-approval:<id>` 인 단계 이벤트는 한 트랜잭션이다. 같은 `request_id` 의 같은
  요청은 저장된 승인(`replayed=true`)을 돌려주고 단계를 다시 바꾸지 않는다. 내용이 다르면
  `request_id_conflict` 다. 재생 응답의 `stage` 는 그 승인이 기록한 단계이지 현재 단계가 아니다.
- **DB 역할**: 쓰기는 `at_strategy_approver`(NOLOGIN·NOINHERIT) 소유의 SECURITY DEFINER 함수
  `review.record_strategy_approval` 하나다. `at_app` 은 이 함수의 EXECUTE만 받고 승인 표 권한은
  없다. `append_non_live_strategy_event` 는 `live` 와 `paused` 를 거부한다. 트리거는 `strategy-approval:`
  참조가 같은 전략·SHA·시장의 승인 행일 때만 `live` 를 받는다. `at_desk_login` 의 `decision/` 경로는 그대로다.
- **역할 준비**: 마이그레이션 실행자가 역할을 만들거나 소유권을 넘길 수 없으면 그 블록만 되돌리고
  경고하며 `at_app` 은 EXECUTE를 받지 못한다(503). DB 관리자가
  `alembic upgrade 20261203_hk8209_merge_heads:20261203_hk8221_approval --sql` 출력의
  `DO $strategy_approver$` 블록만 다시 실행한다. downgrade 는 승인 행이나 `paused` 이벤트가 있으면 거부한다.

### 전략별 활동 읽기 API (hk 8236)

`GET /trading/api/strategy-registry/strategies/{strategy_id}/activity` 는
전략 레지스트리 읽기와 같은 `STRATEGY_REGISTRY_READ_ENABLED` 및
`X-Strategy-Registry-Token` 게이트를 쓴다. 레지스트리 단계·전체 이력과 함께
`status`는 `research`·`mock_running`·`live_running` 중 하나다. 최근 신호와 체결은
전략 ID가 저장되는 소스에서 최대 20개씩 읽는다. 응답의 `sources`는 읽은 원천마다
`available`을 표시하며, 읽을 수 없거나 아직 제공되지 않는 원천을 빈 결과로 위장하지
않는다. 각 원천은 독립 savepoint 안에서 SELECT만 실행한다.

활동 원천은 `review.mock_strategy_orders`(전략 ID와 메타데이터),
`review.kis_mock_signal_ledger`, `review.kiwoom_mock_signal_ledger`,
`review.kis_mock_order_ledger`, `review.kiwoom_mock_order_ledger`,
레벨 플랜 모의 실행기 저널, 그리고 레벨 플랜 ID를 기록한 KIS P2 NXT·US day-market
파일럿 저널이다. `why_not_bought`는 해당 시장의 최신 레벨 플랜 watch 사유와
레벨 플랜 실행기 거부를 담는다. 실행기 거부는 현재 영속화되지 않으므로 해당
원천은 `sources.level_plan_executor_refusals.available=false`와
`reason=not_persisted`로 보고하고 빈 성공 결과로 위장하지 않는다. 저장되지 않은
실행기 콘솔 메시지는 거부 근거로 만들지 않는다. `next_review_date`는 레벨 플랜의 long horizon 행이
있을 때 가장 가까운 검토일이며, 없으면 `null`이다.

**예정 주문·E1 요청 (보드 표시용, 읽기 전용)**: 응답에 추가형 키 세 개가 붙는다.
레지스트리 id 와 계획·의도가 싣는 id 가 다르므로 `plan_scope` 가 둘을 잇는다:
`level_plan.<rule_version>` 은 그 rule version, 레지스트리 픽스처 `level-plan-v1` 과 짝 모의 arm
`level_plan.v1.full_score`·`level_plan.v1.price_only`(hk 8225)는 `level-plan-v1`·`level-plan-v2-rule-1`
두 rule version 의 계획을 읽는다. E1 의도는 `level_plan.*` 이면 그 id, 픽스처면
`level_plan.level-plan-v1`·`level_plan.level-plan-v2-rule-1` 로 찾는다.
`planned_orders`는 watch 사유와 같은 최신 live
배치(`live_batch_predicate`, Fillwire stratrun 이 `/level-plans/v2` 로 읽는 배치)에서 그 rule
version 들의 `state='active'` 행을 계획 시장마다 최대 20개 준다(한 시장이 다른 시장을 밀어내지 않는다. 21번째 행이 있으면 그 시장을 `sources.planned_orders.truncated_markets` 에 적는다)(가격·수량·목표·손절·무효화·만기·venue·session·계좌
유형·trigger). 계획과 무관한 전략은 읽지 않고 `available=true` 빈 목록이다. `execution_children`는
위 E1 id 의 의도와 그 `execution_child_requests` 를 LEFT JOIN
해 최근 20행을 준다. 수량은 decimal 열을 먼저 쓰는 정확한 문자열이다(`upbit_live` v2 는 정수 수량 열이 NULL)(자식 없는 의도 = 발급만 되고 미송신). `toss_live` 행은 `*_krw` 열이 USD
센트이므로 `price_unit=usd_cents`, 나머지는 `krw` 다. stratrun shadow 결정은 stdout 에만 쓰이므로
`stratrun_shadow_decisions` 는 빈 목록이고 `sources.stratrun_shadow_decisions` 가
`available=false`·`reason=not_persisted` 다. 이 키들은 발급·송신·게이트에 영향이 없다.

레지스트리 시장 어휘에 정규 US 시장 `us`를 추가한다. 마이그레이션은 watchlist,
전략 단계 이력, 승인 이력의 CHECK를 함께 넓히며, downgrade는 `us` 행이 남아 있으면
거부한다. 읽기 API는 레지스트리나 저널을 수정하지 않는다.
