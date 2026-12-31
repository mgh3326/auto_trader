# 브로커·레저 계약

작업이 이 분야에 닿으면 관련 절을 처음부터 끝까지 읽는다. 절차는 루트 `AGENTS.md` 의 「작업 시작 전 필독 계약」이다. 아래 목차는 일부 절만 담으므로 `grep -nE '^#{2,3} '` 로 전체 절 목록을 본다.

## 목차

- R4 공통 적용 및 대사 예외
- 지정가 매수 가격 검증 (hk 8071)
- Alpaca Paper 실행 레저 (ROB-84)
- Binance Demo Order Ledger (ROB-298)
- Binance Spot Demo 읽기 전용 스트림 수집기 (hk 6067, 6033 K4)
- 레벨 플랜 모의 실행기 — Binance spot demo (hk 8211)
- 레벨 플랜 모의 실행기 — Alpaca paper, 미국 세션 (hk 8212)
- 레벨 플랜 모의 실행기 — KIS mock KRX (hk 8411)
- Binance Demo 라이브 실행 루프 — 전략 플러그형 (ROB-993)
- H5-LS-ENV-v1 Futures Demo 수동 어댑터 (847)
- TREND-TSMOM-v1 Futures Demo 추세추종 패키지 — 상태 코어·실행기·CLI (hk 4702 CT-3, hk 4719 CT-4, hk 4753 CT-5a)
- 자율 주문 Discord 알림 (hk 7004, 6939 N7)
- Execution Intent Gateway (ROB-1440)
- Execution Ledger HTTP Ingest (fillwire P0)
- Execution Ledger Quarantine (#1175)
- Execution Ledger 교차 소스 중복 체결 (ROB-1379)
- dots 이력 익명화 export (ROB-1438)
- 실거래 회고 (ROB-1439)
- 전략 조정 증거 묶음 (ROB-1458)
- 보호 수량 P 규칙 추종 (#943)
- 기계식 손절과 lot exit plan (ROB-1460)
- KIS live KR ledger lots — get_holdings opt-in (#963)
- KIS 국내 선물 모의 주문 경로 (hk 5946, 선물 T3)
- KIS WebSocket Mock Smoke (ROB-104)
- kis_mock 귀속 사슬 — pre-submit 강제
- Kiwoom mock 귀속 사슬 — pre-submit 강제 (hk 4723)
- kis_mock 4행 Q-46 expired[inference] (#1250)
- KIS Live Order Fill-Evidence Gate (ROB-395)
- KIS live 일별 주문 조회 — 하루 전 종목 (hk 3717)
- KIS Day-Order Expiry by Accept-Session × Side (ROB-671)
- KIS OAuth expiry and issuance cooldown (hk 6583)
- 7-D stale blocker night sweep + KIS expired[inference] (#1112)
- US & Crypto Live Order Fill-Evidence Gate (ROB-407)
- Kiwoom Mock Account Lifecycle (ROB-97 / ROB-319)
- Kiwoom Live Read-Only Market Data (Stage 1)
- NHPLUG Mock Dispatch State Machine (Stage 2)
- 토스증권 Open API (ROB-529)

## 기준 원문 계약

### R4 공통 적용 및 대사 예외

주문 시작 주체는 [AGENTS.md의 R4 표](../../AGENTS.md#최소-하드룰--절대-위반-금지),
운영 권한은 R6을 따른다(`decision/2026-12-14/at-hardrule-cleanup`).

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

### 지정가 매수 가격 검증 (hk 8071)

운영자 결정 `decision/2026-12-02/at-buy-limit-up-to-best-ask`에 따라
`order_validation._preview_buy`의 지정가 매수 검사는 계좌 모드와 무관하게 기존 기준가를
초과하는 주문을 신선한 최우선 매도호가와 기준가 × (1 + `BUY_MARKETABLE_MAX_PREMIUM`)
중 낮은 값까지 허용한다. KIS 국내는 주문 라우팅에 맞춰 KRX 또는 SOR 통합 호가를 읽고,
Upbit는 자체 호가를 읽는다. 호가가 누락되거나 신선도를 증명할 수 없으면 기존 기준가를
상한으로 쓴다. KIS 미국 일반 주문은 확인된 호가 소스가 없어 기존 기준가를 적용한다.
거부 메시지에 적용 기준을 표시한다. Toss와 Alpaca의 별도 주문 경로에는 이 검사가 없다.
파킹 매수의 별도 밴드, 매도 검증, 주문 상한과 실행·승인 게이트는 그대로다.

### KIS OAuth expiry and issuance cooldown (hk 6583)

Self-issued KIS OAuth token cache expiry is the earlier of `now + expires_in` and
`access_token_token_expired`. The latter is parsed only as `YYYY-MM-DD HH:MM:SS`
and interpreted as `Asia/Seoul`; missing or invalid values retain the relative
`expires_in` expiry. This behavior is limited to the existing self-issued
`RedisTokenManager` path. gatewayd and other issuance modes are unchanged.

KIS `msg_cd=EGW00133` is `KISTokenIssuanceRateLimitedError`, not a credential
failure. It is surfaced without an internal retry; the self-issued Redis token
manager records a 60-second issuance cooldown so subsequent refresh callers do
not send another OAuth request during that minute. The cooldown expires and
allows a later attempt. Official references: [KIS token expiry sample](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/auth/auth_token/chk_auth_token.py)
and [KIS auth helpers](https://github.com/koreainvestment/open-trading-api/blob/main/examples_user/kis_auth.py).

### Alpaca Paper 실행 레저 (ROB-84)

대사로 부킹한 매도 저널은 신뢰할 수 있는 브로커 체결 시각이 있으면 이를 `exit_date`에 기록한다. KRW 청산은 수수료 차감 전 `(매도가 - 진입가) × 청산 수량`을 `total_pnl_krw`에 기록한다.

**ROB-1474 모의 크기 상한 예외 (운영자 결정 2026-11-02,
`decision/2026-11-02/mock-trading-all-venues-no-caps`)**: Alpaca paper의
수량·금액 상한을 제거한다. 양수·유한값, 정확한 주문 크기의 승인 패킷 결속,
paper endpoint·예상 계정 검증·기본 비활성·호출별 confirm은 유지한다.
이 예외는 live 주문·다른 전략의 고정 리스크 상수를 변경할 권한이 아니다.

`review.alpaca_paper_order_ledger` — Alpaca Paper 주문 라이프사이클 레코드 (previewed → canceled/filled/unexpected).

- **ORM 모델**: `app/models/review.AlpacaPaperOrderLedger`
- **서비스**: `app/services/alpaca_paper_ledger_service.AlpacaPaperLedgerService` — 모든 쓰기는 이 서비스를 통해서만 허용
- **라우터**: `app/routers/alpaca_paper_ledger.py` — GET 전용 (`/trading/api/alpaca-paper/ledger/...`)
- **MCP 도구**: `alpaca_paper_ledger_list_recent`, `alpaca_paper_ledger_get` (read-only)
- **런북**: `docs/runbooks/alpaca-paper-ledger.md`

**주의**: 서비스는 브로커 mutation 없음. 직접 SQL INSERT/UPDATE/DELETE 금지.

**수량·가격 정밀도 (hk 7195)**: `requested_qty`, `requested_price`, `filled_qty`, `filled_avg_price`, `qty_delta`는 `Numeric(38, 18)`이다(마이그레이션 `20261129_hk7195_alpaca_qty_scale`, 추가형; 이전 `Numeric(20, 8)`은 Alpaca 암호화폐의 9자리 소수를 잘랐다 — 2026-11-29 페이퍼 매도 0.000698249 BTC가 0.00069825로 저장됨). `requested_notional`은 금액이라 `Numeric(20, 4)`로 그대로다. 쓰는 경로(`claim_submit`·`record_submit`·`record_status`·`record_close`·`record_final_reconcile`과 그 호출자 — 주문 응용 계층의 preview, 재대사 서비스의 `_book_transition`)는 브로커 값을 `Decimal(str(...))`로만 받아 정확한 십진 문자열로 저장하며 float을 거치지 않는다. 체결 판정의 수량 비교도 Decimal이다. 이전에 잘린 행은 저장된 그대로 두며 소급 보정하지 않는다. downgrade는 이 다섯 열에 8자리를 넘는 값이나 `Numeric(20, 8)`이 담을 수 없는 크기의 행이 하나라도 있으면 거부한다.

**Alpaca 암호화폐 읽기 표면 (hk 7994)**: 포지션 응답 키는 구분자 없는 `BTCUSD`이고 자산·시세 키는 `BTC/USD`다. 모든 암호화폐 읽기 표면은 `app/core/symbol.py`의 `to_alpaca_pair_symbol`·`to_alpaca_position_symbol` 하나로 정규화한다(USDT·점·하이픈 형식은 거부한다). 암호화폐 계정 읽기(`alpaca_paper_get_account`·`alpaca_paper_get_cash`·`alpaca_paper_list_positions`)와 페이퍼 코호트 암호화폐 쿼트 클라이언트(`AlpacaCryptoQuoteClient`)는 clean 프로필만 쓴다. 기본(주식) 계정 키로 암호화폐를 읽지 않는다. clean 경로가 설정되지 않으면 `unavailable=true`와 닫힌 사유(`alpaca_crypto_route_flag_off`·`alpaca_crypto_route_credentials_missing`·`alpaca_crypto_route_identity_missing`, 조회 함수는 `app/services/brokers/alpaca/config.py`)를 돌려주며 0이나 주식 계정 값을 쓰지 않는다. 프리뷰는 암호화폐 모드에서만 `account_context_reason`으로 같은 사유를 보고한다. 포지션 항목은 암호화폐 모드에서만 `symbol_pair`(`BTC/USD`)를 얻는다. 주식 출력은 바이트 동일하다. 제출·정리·수수료 매칭의 `_normalize_symbol`류 함수는 주식과 암호화폐를 함께 비교하므로 엄격한 암호화폐 정규화로 바꾸지 않는다.
   **플래그 영향(hk 7994)**: API 프로세스 환경에는 `ALPACA_PAPER_CRYPTO_ENABLED`가 없다. 이 플래그를 켜면 (a) clean MCP 프로필이 읽기·프리뷰 도구를 등록하고(주문 제출 도구는 없다), (b) 모의 전략의 `alpaca_paper_crypto` 경로(`require_read_enabled`)가 통과하며, 이 경로의 주문은 여전히 `MOCK_STRATEGY_ENABLED`·호출별 `confirm`·기존 venue 게이트 뒤에서만 나간다, (c) 페이퍼 코호트 암호화폐 쿼트가 clean 경로를 요구하게 된다. 즉 플래그는 주문을 직접 열지 않지만, 모의 암호화폐 주문 경로의 게이트 하나다. 플래그가 꺼진 상태에서 코호트 쿼트는 이전처럼 주식 계정 키로 읽지 않고 `AlpacaPaperConfigurationError`(사유 `alpaca_crypto_route_flag_off`)로 실패한다. 환경 파일은 운영자가 바꾼다.

**Alpaca paper crypto 청산 수량 (hk 6784, hk 7225)**: 청산 크기는 증거 우선이다. 우선 브로커가 반환한 episode별 `held_qty`를 쓰고, 없으면 entry journal meta의 `net_received_qty`를 hk 6890의 `booked_fee_is_consistent`로 같은 fill·base-asset fee와 대조해 검증된 경우 사용한다. 열린 terminal buy에도 `close_due`가 hk 6890 matcher를 fee-feed에 적용하고, 확인된 fee meta는 기존 `record_fee_evidence` 경로로 기록한다. 둘 다 없으면 새 매도 전송 상한으로만 `floor_to_increment(gross_filled_qty * (1 - 0.0025)) - max(quantity_increment, BASE_FEE_SLACK)`를 계산하고 다시 venue increment에 내림한다. 이 하한은 episode의 총 보유량이나 종료 증거가 아니다: 그 상한만 팔았더라도 episode는 열린 상태로 두고 `net_received_unproven / receipt_evidence_required_to_close`를 반환한다. 기존 proven sell fills가 추정 전송 상한을 넘으면 이를 보존하고 새 주문 없이 같은 명시 사유로 막는다. 이후 정확한 fee 증거가 생기면 그 `net_received_qty`에서 proven sell fills를 빼 실제 잔량을 재계산한다. 정확한 net이 sell fills보다 작으면 `exit_attribution_conflict`이며 새 주문을 보내지 않는다. Alpaca crypto 수량은 최대 소수점 9자리지만 fee 반올림 규칙 자체는 문서화되지 않았고, hk 6890은 관측된 0.0007 BTC 사례에서 fee가 요율 계산보다 1e-9 높았음을 기록한다. 따라서 추정은 hk 6890의 base-fee 허용 오차(1e-8)와 venue increment 중 큰 값을 빼 엄격한 하한을 쓴다. 안전 추정이 최소 주문 조건을 만족하지 못하면 주문하지 않고 `exit_quantity_unavailable / safe_estimate_below_minimum`을 반환한다. `qty_available`은 별도 전송 상한이며, 가용량이 wanted 수량보다 작으면 주문하지 않고 `broker_qty_unavailable`을 보고한다. episode 잔량은 계좌 가용량으로 덮어쓰지 않으며, proven sell fills만 잔량에서 차감한다. 같은 실행에서 생성되거나 재개한 leg도 이 규칙을 따른다. 기존 journal 행·열린 episode는 재작성하지 않는다. 수수료 귀속·ledger fee writes/backfill과 fee-derived net P&L은 아래 hk 6890 항목이 소유한다.

**Alpaca paper crypto 수수료·순손익 (hk 6890)**: 순수 규칙 `app/services/alpaca_paper_crypto_fee_evidence.py`,
피드 읽기 `alpaca_paper_crypto_fee_feeds.py`(GET 전용), 백필 `alpaca_paper_crypto_fee_backfill.py`, 수동 CLI
`python -m scripts.reconcile_alpaca_paper_crypto_fees`(기본 미리보기, `--commit`만 서비스로 기록, 스케줄러 없음)
와 `python -m scripts.mock_strategy refresh-fees --venue alpaca_paper_crypto [--confirm] [--dry-run]`. read-only dry-run은
기본 off 전략·Alpaca paper 플래그를 요구하고 `--confirm` 없이 실행할 수 있으며, meta 쓰기에는 `--confirm`이 필요하다. 근거:
[crypto fees](https://docs.alpaca.markets/docs/crypto-fees)(CFEE 예시에 `order_id` 없음, 수수료는 받는
자산에서 부과, 하루 마감 뒤 게시, 등급표, `CFEE`·`FEE` 조회),
[activities reference](https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1)(`FEE`=USD,
non-trade 필드). 어떤 주문도 보내거나 바꾸지 않으며 청산 크기 계산도 바뀌지 않는다.

- **귀속 규칙(전부 만족)**: ① 계좌 = 예상 계좌 suffix 둘이 확인된 clean paper 계좌의 피드. ② 브로커 주문번호,
  `*/USD` 쌍, buy/sell. ③ 그 주문의 FILL 전부에 시각·같은 쌍·같은 side 가 있고 수량 합이 원장(journal)
  체결 수량과 정확히 같다. ④ 모두 한 UTC 날짜 D 이고, 피드를 읽은 범위가 D 를 덮으며, D 가 이미 끝났다. ⑤ D 에 같은 쌍·side 일 수 있는 다른
  주문이 없다 — 시각·심볼·side·주문번호를 모르는 체결도 센다(다르다고 알려진 값만 제외). ⑥ 그 쌍의 D 날짜
  활동 중 side 의 모양만 합한다: 매수 = `CFEE` 음수 `qty`, `net_amount` 0/없음(기초 자산); 매도 = `CFEE`/`FEE`
  음수 `net_amount`, `qty` 0/없음, `currency` USD/없음. `executed` 가 아니거나 모양·날짜·심볼·id 를 읽을 수
  없는 후보, 반복 id 는 거부한다. 문서가 비-crypto 로 적은 `FEE` 하위유형(REG·TAF 등)만 무시한다. ⑦ 합계가
  문서 등급표의 0 아닌 요율(2–25bp) × 체결 수량(매수, 허용 1e-8 기초자산) 또는 × 체결 대금(매도, 허용 0.01
  USD)과 같다. 하나라도 실패하면 기록하지 않고 닫힌 사유만 남긴다: `broker_order_id_missing`,
  `fee_currency_ambiguous`, `fee_fill_set_incomplete`, `fee_activity_unattributable`, `fee_pending_eod`
  (D 진행 중 또는 D+2 까지 활동 없음), `fee_activity_missing`, `fee_activity_unreadable`,
  `fee_activity_coverage_incomplete`, `fee_exceeds_filled_quantity`.
- 🔴 **추측하지 않는 한계**: 매도(USD) crypto 수수료의 문서 예시는 없어 위 모양만 받는다. 활동 `date` 의
  시간대는 문서에 없어 체결의 UTC 날짜로 읽는다(다른 금액은 ⑦이 거부). hk 7195 이전에 8자리로 잘린 원장 행은
  ③에서 불일치해 미기록으로 남는다. 메이커·테이커가 섞여 어느 한 요율도 아닌 합계도 미기록이다.
- **기초 자산 수수료**: `fee_amount`·`fee_currency`(예: BTC)·`net_received_qty = 체결 − 수수료`. USD 환산값은
  만들거나 저장하지 않는다.
- **원장 쓰기**: `AlpacaPaperLedgerService` 만. `record_crypto_fee` 는 `fee_amount IS NULL` 이고 브로커
  주문번호·체결 수량·종결 상태(`filled`/`canceled`/`expired`)가 증거와 같은 행에만, 같은 주문번호의 다른 행에
  수수료가 없을 때만 쓴다(`booked`/`already_booked`/`booked_fee_kept`/`stale_snapshot`).
  `record_crypto_fee_pending` 은 `fee_evidence_reason` 한 열만 쓴다. 🔴 기록된 수수료는 어떤 쓰기도 덮어쓰거나
  지우지 않는다. `reconciled_at` 은 쓰지 않는다. 대상은 `record_kind` `execution`/`reconcile` 행이다.
- **백필 전진**: 후보 = 수수료 없는 종결 체결 행 중 닫힌 사유가 없는 행을 `id` keyset 으로 모두 훑는다.
  풀리지 않는 주문은 사유만 남기고 다음으로 간다. 한 행의 쓰기 실패는 롤백 후 계속한다. 같은 브로커
  주문번호의 후보 둘은 둘 다 `fee_activity_unattributable`. `fee_pending_eod`와
  `fee_fill_set_incomplete`는 재조회 대상이고, `broker_order_id_missing`, `fee_currency_ambiguous`,
  `fee_activity_unattributable`, `fee_activity_missing`, `fee_activity_unreadable`,
  `fee_activity_coverage_incomplete`, `fee_exceeds_filled_quantity`는 닫힌 결과로 후보·피드 시작 범위에서
  제외하며, 수수료 없이 사유를 보존한다. 단, 명시적인 `client_order_id` 재조회는 닫힌 사유도 후보로
  포함한다(`--max-pages`를 늘린 수동 복구). 중복 브로커 주문번호는 재조회 후보만 세지 않고 계좌 원장의
  모든 행에서 확인하므로, 한 중복 행이 닫히거나 다른 행의 쓰기가 실패해도 나머지 행을 유일 주문으로
  오인하지 않는다. 수수료 피드가 페이지 상한
  100에 닿으면 완전히 읽은 가장 오래된 날짜 다음 날을 covered start 로 반환한다. FILL의 날짜 경계뿐 아니라
  CFEE/FEE의 7일 게시 여유도 covered start 에 반영한다. covered start 보다 오래된 체결은 백필이
  `fee_activity_coverage_incomplete`로 미기록 처리하며, 그 닫힌 사유는 다음 실행의 피드 시작점을 고정하지
  않는다. 이 사유는 매처가 해당 leg의 FILL 날짜가 covered start 이전임을 직접 관측한 경우에만 쓴다. FILL
  누락·수량 불일치·식별 불가로 인한 `fee_fill_set_incomplete`는 주문 생성일로 추측해 닫지 않고 재조회한다.
  수수료 합계가 아직 등급 요율과 맞지 않더라도 UTC 체결일 D 뒤 D+2까지는 `fee_pending_eod`로 재조회한다.
  등급 요율과 맞는 합계도 예외가 아니다: 뒤늦은 게시 전의 부분 합계가 낮은 유효 등급에 우연히 맞을 수 있으므로,
  어떤 수수료 합계도 D+2까지 청산 수량 증거로 기록하지 않고 D+3부터 완전히 읽힌 피드의 합계를 확정값으로 쓴다.
  경계를 정할 수 없는 날짜가 상한 페이지에 있거나 페이지 토큰을 잃으면 기존처럼 실패하며 아무것도 쓰지 않는다.
- **전략 에피소드**: `refresh-fees` 는 **closed** Alpaca crypto 진입만 처리한다(수수료는 청산 뒤에 게시된다).
  leg 별 수수료를 journal meta 에 한 번만 기록하고(`record_fee_evidence`), 모든 leg 의 수수료가 기록되고 매도
  합계가 진입의 `net_received_qty` 와 정확히 같을 때만 `net_pnl = Σ(수량×가격 − USD 수수료) − 진입 체결수량×가격`
  을 한 번 기록한다(`record_net_pnl`). 아니면 `net_pnl` 없이 `fee_unbooked`·`exit_leg_unresolved`·
  `fill_evidence_missing`·`fee_fill_mismatch`·`round_trip_incomplete` 중 하나다. 재실행은 기록된 수수료·순손익을
  다시 쓰지 않고, `fee_pending_eod`인 leg만 다시 읽는다. CFEE가 일 종료 뒤 게시되는 지연을 고려한 대기 기간은
  기존 `PENDING_FEE_DAYS = 2`일이다. 활동이 없거나 부분 합계가 일치하지 않으면 UTC 체결일 D 뒤 D+2까지
  기다린 후(D+3부터) `fee_activity_missing` 또는 `fee_activity_coverage_incomplete`를
  닫힌 사유로 보존하고, `fee_activity_unattributable` 등 다른 닫힌 fee 사유도 다시 읽지
  않는다. 낮은 유효 요율에 맞는 부분 합계도 D+2까지 pending 이며, D+3의 완전한 피드 읽기에서 최종 합계를 확인한다.
  `fee_fill_set_incomplete`는 증거 지연일 수 있어 다시 읽는다. 새 피드 읽기는 net P&L 사유가 아니라
  수수료가 없고 은퇴되지 않은 양수 체결량의 leg별로 선택하며, 매도 leg는 에피소드 entry 결정일과 별도
  범위로 본다. 이미 fee 가 기록된 leg 는 절대 바꾸지 않는다. `close-due` 는 이 meta 키를 쓰지 않는다.
  gross `realized_pnl`·상태·수량은 불변이다. `status` 는 `rejected`/`canceled` 진입을 `episode_open` 대신
  `episode_not_filled`로 표시한다. **hk 7225 추가**: Alpaca paper crypto `close-due` 는 새 매도 수량을 정하기 전 열린
  terminal buy entry 의 fee 증거도 같은 matcher 로 확인하고 `record_fee_evidence` 에 한 번 기록할 수 있다.
  이는 검증된 `net_received_qty` 가 실제 episode 잔량임을 증명할 때만 sizing/잔량 대사에 쓰인다. 추정 상한은
  새 sell leg 전송에만 적용하며 entry 종료나 net P&L 증거가 아니다. sell-leg fee 와 fee-derived net P&L 은
  기존처럼 closed episode 의 `refresh-fees` 가 처리한다. gross `realized_pnl`·수량을 소급 재작성하지 않는다.
  `FILL` 행 하나가 필드 검증에 실패해도 피드 전체를 버리지 않는다. 읽을 수 있는 FILL 정체성만 유지하고
  malformed 수량·가격은 미상으로 두어 매처가 `fee_fill_set_incomplete`로 닫는다. `refresh-fees` 결과에는
  해당 `episode_id`와 실패한 leg의 닫힌 reason, 안전하게 읽힌 `activity_type`·activity `id`만 포함하며
  raw payload나 account identity는 출력하지 않는다.

**Alpaca paper 프리·애프터 모의 제출 — `extended_hours` (hk 6497)**: `alpaca_paper_preview_order`와
`alpaca_paper_submit_order`는 선택 인자 `extended_hours: bool = False`를 받는다. 기본값은 기존 요청 본문·
정규화 canonical·hash·`client_order_id`·echo를 바이트 단위로 바꾸지 않는다(테스트가 골든으로 고정).
`true`이면 요청 본문에 `extended_hours: true`가 실리고, 그 값은 canonical에도 포함되어 preview 해시와
`client_order_id`에 묶인다. 패킷은 `execution_extended_hours`로 이 값을 결속하고, submit의 값이 패킷과 다르면
`order_extended_hours_mismatch`로 전송 전에 거부한다. 로컬 거부(브로커 호출 전): `type=limit`과
`time_in_force=day`만 허용한다(Alpaca 문서는 `gtc`도 허용하지만 이 표면은 더 좁게 둔다). 암호화폐 주문은
범위 밖이며 거부한다. 분수 수량은 Alpaca 문서상 프리·애프터에서도 허용되며(거래소 상장·분수 거래 가능 자산
한정), 자산 자격은 브로커가 판정하므로 로컬에서 거부하지 않는다. 근거: Alpaca "Orders at Alpaca"
(https://docs.alpaca.markets/docs/orders-at-alpaca, 2026-11-25 확인)와 "Fractional Trading"
(https://docs.alpaca.markets/docs/fractional-trading, 2026-11-25 확인). 게이트(env·confirm·paper URL·계좌
suffix)와 ROB-1474 전략 CLI는 바뀌지 않았다. 야간(24/5) 세션과 KIS·Kiwoom·실계좌는 범위 밖이다.

### ORB Alpaca Paper foreground runner (hk 7267)

`scripts.orb_paper_run`은 QQQ·NVDA 정규장 한 세션의 수동 foreground CLI다.
기본 dry-run이며 주문·취소는 정확히 `ORB_PAPER_RUNNER_ENABLED=true`와 호출별
`--confirm`, 고정 Alpaca paper URL, 예상 계좌 suffix 2개 검증 뒤에만 허용한다.
스케줄 등록 없이 동작한다. hk 7262 출처 SHA-256과 등록된 공유 rule revision을
가진 동결 variant가 필요하다. 실시간 신호와 현재 및 과거 14개 정규장 RVOL 창에
IEX를 사용한다. SIP 연구 출처와 IEX 신호·paper 체결 P&L은 별도로 기록한다.
hk 7245 shadow는 세션 날짜로만 연결한다.

`orbp-YYYYMMDD-<QQQ|NVDA>-<entry|exit>`는 Alpaca paper 전용이며 실행 원장 claim
승자만 market DAY 주문을 보낸다. 불확실한 전송은 해당 ID로 GET만 한다. exit는 동일
세션·심볼의 terminal buy 체결량과 브로커 매도 가용량을 확인한다. 원장 기록은
`AlpacaPaperLedgerService`, 체결 부킹은 기존 reconcile 서비스가 맡는다.
retro/v1 `manual_paper_orders`가 정확한 ORB ID 형식을 명시적으로 허용하고 exit의
명시 링크로만 entry를 짝짓는다. 실행·중지·사후 점검은
[ORB Paper 런북](../runbooks/orb-paper-runner.md)을 따른다.

### ROB-1474 US paper 전략 에피소드

`review.mock_strategy_orders`는 네 paper/demo venue의 전략 귀속과 전송 journal이다.
유일 writer는 `app/services/mock_strategy/recorder.py`. `record_many`는 계획 전체를
커밋하며 unique client ID + 커밋된 `planned→sending` CAS의 승자만 POST한다.
`sending`/`uncertain`은 조회로만 복구하고, 행 부재·조회 실패로 재전송하지 않는다.
마이그레이션은 intent 변경·sent→planned·terminal 재개·journal 삭제를 거부한다.

US 수동 CLI `python -m scripts.mock_strategy run|close-due|status|refresh --venue alpaca_paper`
는 동결된 ROB-1474 기준선만 사용한다. `MOCK_STRATEGY_US_ENABLED` AND 기존
`ALPACA_PAPER_AUTOMATED_SUBMIT_ENABLED`는 기본 false, 쓰기는 호출별 `--confirm` 필수다.
정확한 paper URL·예상 계좌 suffix 2개·활성 계좌·fresh clock 정규장 검증을 유지한다.
short는 shortable AND easy-to-borrow AND 계좌 shorting 허가 뒤 정수 수량만 보낸다.
`refresh` 조회 예시는 `python -m scripts.mock_strategy refresh --venue alpaca_paper --dry-run`이며,
commit에는 `--confirm`이 필요하다. 계좌 결속 후 accepted/partially_filled/filled leg의
`client_order_id`로 주문 GET과 모든 페이지의 FILL activity GET만 수행하고, 기록 변경은
recorder 경유다. `--dry-run`은 예상 상태를 출력하고 journal을 쓰지 않는다.
`sending`/`uncertain`은 이 경로에서도 재전송하지 않는다. entry의 `opened_at`과 leg의
`meta.filled_at`은 broker fill time 우선, 시간 증거가 없으면 안정된 관측 시각이며
`meta.evidence_observed_at`은 가장 최근 관측 시각이다. retro `fill_time`은 종료 exit leg의 broker 시각과 `fill_time_basis`를 내고
`closed_at`은 journal 종료 증거 시각으로 유지한다. journal `cover`의 Alpaca `broker_side`는 `buy`다.
직전 완결 세션으로 신호를 만들고 h번째 후속 XNYS 세션 개장에 만기가 온다.
만기 청산은 terminal entry의 양성 fill 증거 수량만, 청산 fill 전에는 closed/P&L 없음.
US 사전 eligibility/session/shape 검사는 claim 전과 POST 직전에 둘 다 실행한다.
초기 거부는 planned 유지, claim 뒤 양성 no-POST 거부만 terminal rejected(0 fill)이며
POST 경계 뒤 오류·취소는 sending/uncertain 예약을 유지한다. 청산은 durable indexed
leg로 기록하고 모든 선행 leg의 terminal 증거 뒤에만 proven fill을 뺀 잔량을 새 leg로
보낸다. uncertain/nonterminal leg는 후속 leg를 막는다.
`decision/2026-11-20/at-mock-uncertain-and-data-gaps` 항목 1에 따라 Alpaca paper의
동일 client_order_id 조회가 HTTP 404를 반환한 경우에만, 브로커 주문 결속과 체결
증거가 없는 sending/uncertain leg를 recorder가 `rejected`(0 fill,
`broker_confirmed_absent`)로 종결한다. 그 뒤 close-due는 기존 인덱스 규칙에 따라
잔량만 새 client_order_id로 한 번 전송한다. 설계 세션 ESC 답 591964에 따라
정확히 일치하는 HTTP 200 주문 증거는 결속과 체결 기록을 복구하며, 같은 실행에서
해당 에피소드의 새 주문은 보내지 않는다. echo 불일치·빈 응답·예외·타임아웃·5xx는
sending/uncertain 상태와 예약을 유지한다.
`decision/2026-11-21/at-binance-demo-not-found`에 따라 `binance_spot_demo`에도 같은
종결 규칙을 둔다(Binance futures demo·Alpaca·live는 불변): 동일 client_order_id의
`GET /api/v3/order`가 HTTP 400 본문의 `code == -2013`(메시지 문구가 아니라 파싱한 코드,
`BinanceDemoOrderNotFound`)을 돌려주고 **그리고** 그 심볼의 `myTrades`(leg 창 시작 이후,
limit 1000)가 완전하게 읽혔으며 다른 원장 주문에 귀속되지 않은 같은 방향 체결이 없을 때만
recorder(`confirm_binance_spot_absence`)가 주문 결속·체결 증거 없는 sending/uncertain leg를
`rejected`(0 fill, `broker_confirmed_absent`, `no_order_proven`)로 종결한다. 창 시작은
진입 leg는 `exit_due_at − horizon`(결정 시각), 청산 leg는 진입의 `exit_due_at`이다.
`limit` 개수만큼 반환된 읽기(잘림 가능)·판독 불가 행·체결 발견·빈 본문·다른 코드·5xx·
타임아웃·예외는 상태와 예약을 유지하고 원래 오류가 `unresolved`로 보고된다. 진입이
종결되면 청산할 포지션이 없고, 청산 leg가 종결되면 close-due는 기존 인덱스 규칙대로 증명된
잔량만 새 client_order_id로 한 번 보낸다(같은 ID 재전송 없음). `--dry-run`은 보고만 하고 쓰지 않는다.
US due 에피소드의 일반 오류는 `episode_status=unresolved`와 예외 클래스만
보고하고 다른 청산은 계속한다. CLI는 nonzero이며 durable 상태/재시도 권한을
만들지 않는다. 계좌/세션 게이트는 루프 밖에서 유지하고 프로세스 취소는 전파한다.
Alpaca의 `done_for_day`/`stopped`/`suspended`/`pending_replace`/`pending_cancel`/
`replaced`/`calculated`/`held`는 검증된 누적 fill과 함께 관찰하되 nonterminal로
유지한다. 이 상태만으로 entry 청산이나 잔여 exit leg를 만들지 않으며, 미지 상태·
귀속 불일치·누적 fill 감소는 uncertain으로 남긴다.
별도 paper 전략 어댑터의 own journal은 공매도와 cover를 지원하며 기존 수동 MCP의
보유 매도 전용 coordinator를 완화하지 않는다. 스케줄·배포 없음.
US 종목 전환(hk 5518): `close-due`/`status`의 반복 가능한 `--symbol-change OLD=NEW`는
운영자 선언이며 기업행위 자동 추론은 없다. 옛 자산 부재/비활성·옛 포지션 없음·새 자산
active·같은 방향 새 포지션 ≥ 미청산 에피소드 잔량 합을 브로커 읽기로 증명할 때만 청산
leg를 새 심볼로 보내고(echo 검증 포함) 저널 `meta.symbol_change`에 원래 심볼과 매핑을
남긴다. 하나라도 불충분하면 전송 0·planned 유지이며 sending/uncertain leg는 매핑과
무관하게 재전송하지 않는다. 플래그 없는 출력은 불변이다.
런북: `docs/runbooks/rob1474-us-paper-strategy.md`. DB round trip/동시 claim은 CI에서 검증한다.

### Binance Demo Order Ledger (ROB-298)

`binance_demo_order_ledger` — unified Demo execution lifecycle ledger. Keyed by `product` discriminator (`spot` in PR 1; `usdm_futures` reserved for PR 2). All writes via service layer.

- **ORM 모델**: `app/models/binance_demo_order_ledger.BinanceDemoOrderLedger`
- **서비스**: `app/services/brokers/binance/demo/ledger/service.BinanceDemoLedgerService` — 모든 쓰기는 이 서비스를 통해서만 (8개 `record_*` 메서드)
- **리포지토리**: `app/services/brokers/binance/demo/ledger/repository.BinanceDemoLedgerRepository` — 서비스 내부 전용 (AST guard로 외부 import 금지)
- **상태 머신**: `BinanceDemoInvalidStateTransition` — `planned → previewed → validated → submitted → filled → closed → reconciled` + `cancelled`/`anomaly` branches
- **Spot 실행 어댑터**: `app/services/brokers/binance/spot_demo/execution_client.BinanceSpotDemoExecutionClient` — `demo-api.binance.com` only; mutation은 `submit_order(..., confirm=True)` 만
- **CLI**: `scripts/binance_spot_demo_smoke.py` (default-disabled, 5 modes)
- **런북**: `docs/runbooks/binance-spot-demo-smoke.md`

**안전 경계**:
- **Demo 전용 호스트**: Spot Demo는 `demo-api.binance.com`만 허용 (`assert_spot_demo_host`); live/mainnet/testnet host는 transport 레이어에서 fail-closed (`_DEPRECATED_TESTNET_HOSTS` deny-list 유지)
- **Default-disabled**: `BINANCE_SPOT_DEMO_ENABLED=true` 미설정 시 `BinanceSpotDemoDisabled`
- **Per-call operator gate**: `submit_order(..., confirm=True)` 매 호출마다 명시되어야 실 HTTP 발생; default는 `SpotDemoDryRunResult`
- **TESTNET env vars do nothing**: `BINANCE_TESTNET_*`는 Demo trading을 활성화 못함 (테스트로 증명)
- **Sizing**: LOT_SIZE.stepSize floor, MIN_NOTIONAL guard, round-up 금지 — cap 초과면 blocked
- **열린 루트 상한은 범위별로 분리 (hk 8707)**: `reserve_root_planned`의 전역 상한은 메타데이터 `source` 기준 서로소 세 범위에서 따로 센다 — hk 7405 라운드트립(`hk7405-demo-roundtrip`), 스팟 데모 MCP(`hk8701-binance-demo-mcp`), 그 밖의 모든 루트(TREND·스모크 등, 레거시). 한 범위의 루트는 다른 범위의 상한에 들어가지 않는다. 종목당 1 열린 루트 거부와 advisory lock은 범위와 무관하게 전체 원장에 적용된다.
- **선물 path**: PR 2에서 별도 `futures_demo/` backend로 추가 (아래 참고)
- **스케줄러 활성화 없음**: TaskIQ/cron/Prefect 연결 없음. CLI에서만 호출
- **프로덕션 cutover gate**: alembic 마이그레이션은 PR에 포함되지만 설계 세션이 별도로 `alembic upgrade head` 실행
- **D2 remediation root reconcile (#1268)**: `scripts/binance_spot_demo_d2_root_reconcile.py`
  (`app/services/brokers/binance/spot_demo/d2_root_reconcile.py`) — `filled` 인
  `d2_remediation_single` SPOT 루트만 서비스의 `record_closed` → `record_reconciled` 로
  종결한다. preview 기본·`--commit` 적용·`--ids` 정확한 목록(최대 3)·`--reason`/`--actor` 필수.
  모든 id 가 D2 바운드 주문과 일치하고 Spot Demo 읽기 전용 `GET /api/v3/order` 가
  `FILLED`+심볼·사이드·타입·수량·지정가·TIF·주문번호 일치를 보여야 하며, 하나라도 부적격·증거
  불일치·조회 실패면 배치 전체 거부·무변경. 이미 이 도구로 종결된 배치는 no-op. 감사 기록은
  `extra_metadata["d2_root_reconcile"]`(마이그레이션 0). 🔴 직접 SQL·삭제·주문 경로 없음,
  실행은 설계 세션이 맡는다(런북 §8)

**Spot Demo 주문 MCP 도구 (hk 8701, 운영자 2026-12-11 hk 8699)**: DEFAULT 프로필에만 `binance_demo_preview_order`·`binance_demo_submit_order`·`binance_demo_cancel_order`·`binance_demo_get_order`·`binance_demo_list_orders`·`binance_demo_get_balances`·`binance_demo_reconcile_orders` 일곱 개가 등록된다(`app/mcp_server/tooling/binance_demo_orders.py`, 서비스 `app/services/brokers/binance/spot_demo/mcp_orders.py`, crypto 레인 basis `spec:binance-demo-orders`). 🔴 새 env 플래그는 없다: 기존 `BINANCE_SPOT_DEMO_ENABLED`가 정확히 `"true"`일 때만 등록되고(`settings.BINANCE_SPOT_DEMO_ENABLED`는 그 env의 거울이며 `1`/`yes`/`TRUE`는 열지 않는다), 호출마다 실행 클라이언트 `from_env()`가 게이트·자격증명·호스트 allowlist를 다시 fail-closed로 검사한다. URL·호스트 인자는 없고 `demo-api.binance.com` 외에는 닿지 않는다. USD-M 선물 demo·live Binance·스케줄러는 범위 밖이다.
- **preview**는 읽기 전용이다(원장·POST 0): LOT_SIZE 내림 정렬(올림 금지, `suggested_qty` 제시)·PRICE tick·MIN_NOTIONAL·잠금 상수 주문당 명목 상한(1,000 USDT, 인자로 올릴 수 없음)·무료 잔고를 확인하고 정확한 symbol/side/type/qty/price에 묶인 `approval_hash`(5분)를 낸다. LIMIT(GTC/IOC/FOK)과 MARKET(수량 기준)을 받는다.
- **submit**은 `dry_run=True`가 기본이며 `dry_run=False`는 `confirm=True`와 같은 주문의 `approval_hash`를 요구한다. client order id는 정규화한 주문 내용과 UTC 날짜의 결정적 함수(`bdm-<24hex>`)라 같은 의도의 두 번째 submit은 항상 기존 행을 가리키며 아무것도 보내지 않는다(의도적 반복은 `intent_key`). 🔴 송신 순서: `BinanceDemoLedgerService`로 `planned` 클레임을 **POST 전에 커밋**(BUY·소유한 filled BUY 루트가 없는 SELL은 `reserve_root_planned` 루트 — 전역 열린 루트 3·종목당 1(hk 8707: 이 3은 메타데이터 `source=hk8701-binance-demo-mcp`인 이 표면의 루트만 센다. TREND·스모크 등 다른 루트와 hk 7405 라운드트립 루트는 이 상한에 들어가지 않고, 이 표면의 루트도 그쪽 상한(`count_open_root_lifecycles`의 레거시 범위)에 들어가지 않는다. 종목당 1(같은 product·instrument의 열린 루트 거부)과 advisory lock은 그대로다), 소유한 filled BUY 루트가 있는 SELL은 그 `parent_client_order_id`를 가진 청산 leg) → `previewed` → `/order/test` → `validated`(+`send_state="sending"` 커밋) → POST. Binance의 음수 코드를 가진 4xx는 미체결이 증명된 거절이라 행을 `cancelled`로 닫고, 그 밖의 타임아웃·5xx·판독 불가 응답은 행을 `validated`+`sending`으로 남긴 **uncertain**이며 재전송하지 않는다.
- **체결은 submit 응답으로 기록하지 않는다.** `reconcile`이 주문 조회(`GET /order`)와 `myTrades`의 수량 합이 `executedQty`와 일치할 때만 `filled`(수량·평균가·수수료·증거)로 기록하고, 일치하지 않으면 `evidence_incomplete`로 둔다. uncertain 송신은 브로커에 주문이 있으면 `submitted`로, `-2013`이면서 송신 후 5분이 지나고 그 심볼에 송신 이후 체결이 없을 때만 `cancelled`로 닫는다. reconcile은 `dry_run=True`가 기본이고 쓰기는 `confirm=True`가 필요하며 주문을 보내거나 취소하지 않는다. 소유한 청산 leg가 보유 수량 이상 체결되면 부모 루트를 `closed`로 둔다.
- **cancel**은 이 도구가 원장에 쓴 행(`extra_metadata.source=hk8701-binance-demo-mcp`)의 `client_order_id`만 대상으로 하며 `confirm=True`가 필요하다. 브로커가 이미 체결·부재를 알리면 원장을 바꾸지 않고, 체결 수량이 있는 취소 응답도 원장을 바꾸지 않는다(reconcile이 증거로 처리). 일괄·전체·심볼 단위 취소는 없다.
- **읽기**: `get_order`(소유한 행의 원장+브로커 상태), `list_orders`(최근 spot 원장 행, 선택적으로 브로커 열린 주문과 `ledger_owned` 표시), `get_balances`(0이 아닌 자산의 `asset/free/locked`뿐 — 계정 플래그는 반환하지 않는다, `get_nonzero_balances`).
- Spot Demo `submit_order` 호출자 목록(`tests/services/brokers/binance/spot_demo/test_spot_demo_submit_callers.py`)에 `mcp_orders.py`가 운영자 권한 근거와 함께 올라 있다. 테스트: `tests/services/brokers/binance/spot_demo/test_mcp_orders.py`(가짜 transport — 실제 클라이언트·서명·호스트 훅 위의 `httpx.MockTransport`), `tests/mcp_server/test_binance_demo_orders_tools.py`(게이트·표면).

**USD-M Futures Demo (ROB-298 PR 2)**:
- **실행 어댑터**: `app/services/brokers/binance/futures_demo/execution_client.BinanceFuturesDemoExecutionClient` — `demo-fapi.binance.com` only; mutation은 `submit_order(..., confirm=True)`만; close 주문에는 `reduce_only=True` 필수
- **호스트 분리**: `FUTURES_DEMO_HOSTS = {demo-fapi.binance.com}`, Spot Demo (`demo-api.binance.com`)와 disjoint; live/testnet futures (`fapi.binance.com`, `testnet.binancefuture.com`) 차단
- **env namespace**: `BINANCE_FUTURES_DEMO_*` 전용 (Spot Demo와 비공유)
- **Leverage**: `1x` 강제 (`set_leverage` echo로 검증; mismatch → `BinanceFuturesDemoLeverageMismatch`). ROB-1474만 고정된 당일 short 배치에서 포지션·미체결이 없는 심볼을 확인 후 isolated와 1x로 설정할 수 있다. 해당 경로는 설정 후 재조회한다.
- **Position mode**: One-way only (Hedge → `BinanceFuturesDemoHedgeModeBlocked`)
- **Symbol allowlist**: `XRPUSDT` (default), `DOGEUSDT`, `SOLUSDT` (fallback). `BTCUSDT` 제외 (MIN_NOTIONAL=50 > cap=10). operator `--allow-symbol` override 시도해도 excluded list 우선
- **Reconcile gate**: 클로즈 후 open orders empty AND position flat 둘 다 만족해야 `reconciled`. 둘 중 하나라도 dirty면 `anomaly` 기록
- **`status=NEW` reconcile (ROB-305 §4)**: MARKET submit이 `NEW`를 반환해도 즉시 성공/실패로 단정하지 않음. `submitted → closed` 직행 금지(상태머신이 차단). fill 증거는 submit status → bounded `GET /fapi/v1/order` poll(`_FILL_RECONCILE_MAX_POLLS`, 무한 루프 없음) → non-flat positionRisk 순으로 확인 후에만 `filled` 기록. fill 증명 불가인데 account가 flat + open orders 0이면 close row를 `anomaly`로 기록하고 exit 2 (clean success로 위장 금지). 단일주문 status 조회는 `BinanceFuturesDemoExecutionClient.get_order`
- **계정 전체 조회 (ROB-993 R3 추가)**: `get_all_positions()`/`get_all_open_orders()` — `symbol` 파라미터 생략 시 Binance가 전종목 데이터 반환하는 것을 그대로 노출(additive, 기존 `get_position(symbol=...)`/`get_open_orders(symbol=...)` 동작 불변). 공유 Demo 계정에서 신호 symbol이 아닌 다른 symbol의 기존 포지션/미체결도 감지해야 하는 소비자(ROB-993 strategy loop)용
- **CLI**: `scripts/binance_futures_demo_smoke.py` (default-disabled, 5 modes)
- **런북**: `docs/runbooks/binance-futures-demo-smoke.md`

### Binance USD-M demo live-pair shadow (hk 7516)

운영자 목표(2026-11-30): 라이브 결과를 데모로 얼마나 할인해야 하는지 측정한다. 패키지
`app/services/brokers/binance/usdm_demo_live_pair/`와 수동 CLI
`scripts/binance_usdm_demo_live_pair.py`(`preview|run|status|report`)만 있다. 스케줄 등록은
없고 `deploy/dagu/at-binance-usdm-demo-live-pair/`는 일일 읽기 전용 리포트의 미등록 사본이다.

- **게이트**: `BINANCE_DEMO_LIVE_PAIR_ENABLED`가 정확히 `"true"`여야 모든 모드가 동작한다(기본 off,
  DB·네트워크 전에 거부). `run`은 추가로 `--confirm`이 필요하다. 데모 전송은 기존
  `BINANCE_FUTURES_DEMO_ENABLED`와 데모 자격증명을 그대로 쓴다(`demo-fapi.binance.com`만).
- **라이브 계정 불변**: P4 저널(`review.binance_usdm_pilot_events`)은 SELECT만 한다. 라이브 계정에
  주문·취소를 보내지 않는다. 라이브 소득 읽기는 P4 readiness 클라이언트의 `/fapi/v1/income` 하나다
  (`live_income.py`, 정적 테스트가 주문 경로 부재를 고정한다).
- **무엇을 미러링하나**: 종료 증거가 있는 P4 라이브 행동(진입 또는 청산)마다 같은 방향·같은 수량의
  IOC 지정가 데모 주문 한 건. 가격 규칙은 P4와 같다(BUY는 데모 ask×1.002 내림, SELL은 데모 bid×0.998
  올림, 틱 단위). 라이브가 주문을 보내기 전에 거부된 claim(`reason` 있음)과 아직 종료되지 않은 claim은
  미러링하지 않는다. 진입은 라이브 수량 그대로, 명목 63 USDT 초과는 거부한다. 청산은 reduce-only이며
  데모 보유를 넘지 않는다. 데모에 보유가 없거나 방향이 다르면 열지 않는다.
- **클레임 규율**: 데모 행의 `client_order_id`는 P4 claim key에서 결정적으로 만든다
  (`pl`+sha256 30자). 행은 `BinanceDemoLedgerService`의 `reserve_root_planned`(진입) 또는
  `record_planned`(청산)로 POST 전에 커밋한다. 기존 행은 재전송하지 않고 `get_order`로만 정산한다.
  메타데이터 `source="hk7516-demo-live-pair"`, `pair_of=<P4 claim key>`, 자격증명 지문을 쓴다.
- **거부(전송 0건)**: 데모 계정이 격리·1x가 아니거나, 기대 포지션과 다르거나(TREND 포지션 포함),
  같은 심볼에 미체결 주문이 있거나, 같은 종목에 열린 루트가 있으면(공유 원장의 instrument 규칙)
  `unresolved`로 그 심볼의 뒤 행동을 멈춘다. 데모 호가가 5초보다 오래됐거나 교차하면 거부한다.
  공유 루트 상한(4)은 원장의 기존 카운트를 그대로 쓴다. 그 카운트에는 TREND·스모크 루트도 포함된다.
- **TREND 심볼 건너뛰기 (hk 7643)**: TREND-TSMOM-v1은 같은 데모 계정을 쓴다(운영자 결정 2026-12-01: 새 데모 계정을
  만들지 않는다). 모든 모드는 데모 주문 전에 TREND 상태를 SELECT로만 읽는다 — CLI가 `TrendStateService`의 읽기 메서드
  (`list_active_signals`·`list_unresolved_intents`·`list_held_signal_windows`·`get_signal`)로 스냅샷을 만들어 러너에 넘기고,
  페어 패키지는 TREND 패키지를 import하지 않는다(TREND 정적 경계는 이 CLI에 `trend.state` import 하나만 허용). TREND가
  가진 심볼은 활성 신호(`entry_reserved`·`holding`·`uncertain`)와 비종결 의도(`reserved`·`sending`·`acknowledged`·
  `evidenced`·`uncertain`)의 신호 심볼, 그리고 P4 claim 시각을 덮는 증명된 TREND 보유 창 `[entered_at, exit_at)`이다(창 덕분에
  TREND가 나간 뒤 늦게 미러링되지 않는다). 그 심볼의 새 P4 행동은 `skipped`·`trend_lane_symbol`, 건너뛴 진입의 청산은
  `skipped`·`trend_lane_entry_skipped`이며 데모 읽기·claim·주문이 없다. 이미 claim된 페어 행은 건너뛰지 않고 조회만으로
  정산한다(재전송 없음). TREND 읽기가 실패하거나 불완전하면(신호 없는 의도 포함) 모든 페어가 `blocked`·
  `trend_lane_unreadable`이고 종료 코드 1이다. TREND 포지션을 닫거나 줄이거나 상계하지 않으며 TREND 표에 쓰지 않는다.
  TREND가 아닌 심볼의 외부 포지션 가드는 그대로다. `status`는 행마다 `pair_state`(`claimed`·`skipped`·`not_mirrored`·
  `blocked`)와 사유를, `report`는 `demo.status="skipped"`·`skip_reason`·`pair_counts`·`trend_lane`을 낸다. 건너뛴 페어는
  집계에 들어가지 않는다. 건너뛰기는 저장하지 않고 실행마다 TREND 상태에서 다시 판정한다.
- **한계(열린 결정)**: 이 태그는 기존 공유 루트 카운트에 포함된다. 따라서 열린 페어 루트가 TREND
  루트 상한에 계산된다. 태그를 상한에서 빼는 것은 공유 캡 의미를 바꾸는 일이라 이 PR은 하지 않았다.
- **보고**: `report --date YYYY-MM-DD [--out PATH]`는 UTC 날짜의 행마다 라이브·데모 체결가, 수량,
  슬리피지(bp, 결정 호가 대비, 비용 양수), 수수료, 실현손익, 펀딩을 낸다. 집계는 평균·중앙값이며
  양쪽이 모두 알려진 쌍만 센다. 알 수 없는 값은 `null`이며 0으로 채우지 않는다. 데모 소득은
  사용자 체결의 `commission`·`realizedPnl`과 `FUNDING_FEE` 구간 합이다. 라이브 소득은 체결 시각 ±2초의
  `COMMISSION`·`REALIZED_PNL`(주문 id 없음, 근거 `time_window_2s`)과 진입~마지막 청산 구간의
  `FUNDING_FEE`다. 라이브 소득 구간이 1000행에 닿으면 `unavailable`이다.
- **P4 저널 읽기 실패**: 손상된 결과 증거(주문 id 형식 오류 등)는 실패로 닫는다. 엔벨로프(`reference`,
  `limit_price`)가 없는 오래된 claim은 미러링하지 않고 `skipped_claim_keys`로 따로 나열한다.
- **테스트**: `tests/services/brokers/binance/usdm_demo_live_pair/`(순수 계획, 저널 투영, 보고 수학, 게이트,
  CLI 거부, 가짜 클라이언트의 POST 전 클레임 순서와 재실행 무전송, 정적 경계). DB 왕복 테스트는 없으며
  로컬 검증 범위 밖이다(CI 몫).

### Binance USD-M Demo DOGEUSDT round trip (hk 7405)

운영자 결정 `decision/2026-11-29/at-hk7405-demo-scope`와 설계 세션의 exact-tag 제외 확인.
수동 CLI `python -m scripts.binance_usdm_demo_roundtrip {preview,run,status,recover}`는
`demo-fapi.binance.com`의 DOGEUSDT 한 종목만 사용한다. `preview`와 `status`는 읽기 전용이다.
모든 모드는 `BINANCE_FUTURES_DEMO_ENABLED`가 정확히 `true`일 때만 동작하고, 주문 가능한
`run`과 `recover`는 호출마다 `--confirm`이 필요하다. 스케줄러 연결은 없다.

- 공용 원장의 `usdm_futures` root 중 `metadata.source == "hk7405-demo-roundtrip"`인 행만 전용 cap 1에
  포함한다. 기존 smoke cap 1과 TREND cap 4는 이 정확한 태그만 제외하며 기존 행의 포함 조건을 유지한다.
  같은 종목에 대한 기존 open root 차단과 공유 원자적 예약 잠금은 유지한다. TREND 상태 테이블이나
  다른 종목의 포지션을 조회하거나 쓰지 않는다. 기존 stale-reservation reconciler도 전용 root를 해제하지 않는다.
- 진입 전 DOGEUSDT 포지션·일반 및 조건부 미체결 0, one-way·isolated·1x를 읽어 확인한다. 설정은 읽기만 한다.
  진입은 5초 이내 REST ask의 +20bp 이내 LIMIT IOC이며 venue minimum보다 1% 여유를 두고
  lot step에 올림하되 지정가 명목 10 USDT를 초과하면 거부한다. 청산은 신선한 bid의 -20bp 이내
  reduceOnly LIMIT IOC이고 원장 잔량과 동일한 브로커 잔량만 사용하며 최대 3회 시도한다.
- 고정된 주문당 ID가 원장 claim 키다. 모든 POST 전에 claim을 커밋한다. 응답이 불명확하거나
  프로세스가 중단되면 `recover --confirm`이 해당 ID를 조회하며 동일 claim을 다시 보내지 않는다.
  IOC 종결 증거에서 실제 체결, 체결 평균가와 취소 잔량을 기록한다. 마지막 청산 뒤 DOGEUSDT
  포지션과 미체결이 모두 0이어야 대사를 완료한다.
- 주문별 `userTrades` 수량·commission을 확인하고 거래 ID별 `REALIZED_PNL`과 `COMMISSION`
  income을 대사한다. 주문 시간 범위의 `FUNDING_FEE` 행을 기록한다. 정산 시각을 지나지 않았으면
  `funding_not_exercised`로 기록한다. 증거가 불완전하면 기존 claim을 보존하고 종료한다.

### 레벨 플랜 모의 실행기 — Binance spot demo (hk 8211)

운영자 방향 `decision/2026-12-03/at-intraday-validation-direction`(저장 데이터로 실제 사고판다, 모의 베뉴가 세션을 맡으면 모의 먼저). 저장된 레벨 플랜(hk 7464/8002/8003)의 최신 `binance` 배치(USDT 현물, 항상 `mock_only`)의 `active` 매수 플랜을 Binance spot demo(`demo-api.binance.com`)에서 실행하는 수동 CLI다. 🔴 모의 전용이다: 실계좌 브로커·주문·승인·MCP·라우터 모듈을 import하지 않고(정적 AST 테스트 + 새 인터프리터 `sys.modules` 검사), E1 게이트웨이·Fillwire를 쓰지 않는다. 스케줄러 등록 없음(`deploy/dagu/at-level-plan-mock/`은 미등록 사본이며 매분 24/7).

- **표면**: `app/services/level_plan_mock_executor/`(`core` 순수 결정 · `journal` 식별자·episode 읽기 · `adapter` 베뉴 어댑터 · `runner` 한 번의 실행 · `constants` 잠금 상수·게이트) + `scripts/level_plan_mock_executor.py --venue binance_spot_demo [--once] [--dry-run|--confirm]`. 베뉴별 코드는 `VenueAdapter` 프로토콜 뒤에만 있다 — hk 8212(US Alpaca paper, 아래 절)가 같은 코어를 재사용한다. 플랜은 읽기 전용 `read_current_v2`로만 읽는다.
- `--loop [--interval 60]`은 같은 `--once` 본문을 설정한 주기 경계마다 반복하고 매 반복 게이트를 다시 읽으며, 게이트가 꺼지면 정상 종료하고 SIGTERM은 반복 사이에서만 처리하며(401·403·418·429는 종료 코드 2로 종료), Alpaca paper는 04:00–20:00 ET 밖 반복을 DB·브로커 호출 없이 건너뛴다.
- **게이트(전부 DB·네트워크 전에 거부)**: `LEVEL_PLAN_MOCK_EXECUTOR_ENABLED` 정확히 `"true"`(기본 off) AND 기존 Binance spot demo 게이트(`BINANCE_SPOT_DEMO_ENABLED`, 그리고 `build_broker`가 요구하는 기존 `MOCK_STRATEGY_ENABLED`, 호스트 allowlist, `BINANCE_SPOT_DEMO_EXPECTED_FINGERPRINT`) AND 호출별 `--confirm`. `--dry-run`(기본)은 같은 env 게이트가 필요하지만 `--confirm`은 없어도 되고, 플랜·저널·시세·거래소 필터를 읽기만 하며 어떤 행도 쓰지 않고 주문·취소를 보내지 않는다(결정은 `would_place`/`cancel`/`hold`로 출력). dry-run은 브로커 증거 갱신을 하지 않으므로 저널의 마지막 상태 기준이다.
- **잠금 상수**(`constants.LOCKED_LIMITS`, env·CLI로 바꿀 수 없고 `assert_limits_locked`가 시작 시 독립 리터럴과 대조): **진입 주문당 명목 1,000 USDT**(수량×지정가, 청산 주문은 포지션을 막지 않도록 이 상한을 받지 않는다), **실행당 새 진입 5건**(플랜의 `scoring_rank` 순), 손절 시도 3회. 올리려면 새 운영자 결정이다.
- **episode와 식별**: episode = (심볼, `plan_version`). hk 8003 규칙상 같은 실행 필드를 다시 말하는 새 배치는 새 `plan_id`·같은 버전의 행이므로, 진입은 journal에서 (심볼, 버전)으로 찾아 **버전당 한 번**만 낸다. `client_order_id = lpm-<leg 머리글자><seq>-<sha256 22자>`(입력 (venue, 시작 plan_id, version, leg, seq), 36자 이내)이고 한 episode의 모든 leg는 시작 plan_id를 쓴다. strategy id는 `level_plan.<rule_version>`, leg meta에 `plan_id`·`plan_version`·`batch_id`·`scoring_run_id`·`leg`·`seq`·`limit_price`·플랜 스냅샷(목표·손절·무효화·만기·트리거 — 청산은 이후 배치에 의존하지 않는다)을 둔다.
- **진입**: 플랜이 `active`·매수·`mock_only`·트리거 `ask_at_or_below`·주문가 `limit_at_plan`이고(hk 8002 형태 `price_at_or_below`는 `trigger_not_supported`), 만기 전이고 더 새로운 버전이 없으며, 신선한(≤ 플랜 `max_quote_age_seconds`=5초) 같은 세션·venue의 호가에서 `trigger_rules.evaluate`가 발화하고, 최우선 매도호가가 무효화 가격 **초과**이고 최우선 매수호가가 손절가 **초과**일 때 `min(order_price.lower, upper)`를 호가 단위로 **내림**한 지정가 GTC 매수 하나를 낸다(플랜 상한 초과 금지). 수량은 거래소 step으로 내림하며 최소 미만이면 보내지 않는다(올림 금지).
- **호가 신선도**: spot demo의 공개 REST `bookTicker`는 거래소 시각이 없으므로 **응답을 받은 우리 시각**을 관측 시각으로 쓴다(`observed_at`). 거래소 시각 기준 신선도가 아니다.
- **목표**: 진입에 **증명된 체결**(venue 주문 조회 + `myTrades` 수수료 대조)이 있고 진입이 종결(전량 또는 취소 후 부분 체결)된 뒤에만, 증명된 순수신 수량(체결 − 기초자산 수수료, step 내림)으로 플랜 목표를 호가 단위로 **올림**한 지정가 매도 하나를 낸다. 응답 본문의 체결 주장은 근거가 아니다.
- **손절·래치**: 신선한 최우선 매수호가가 손절가 이하이면 working 진입·목표를 먼저 취소하고(증거 재조회로 종결을 확인), 남은 증명 포지션에 `min(bid, stop)`를 내림한 지정가 매도 하나를 낸다. 손절 leg가 하나라도 있으면 episode는 **래치**된다: 새 진입·목표를 내지 않고, 잔량이 남으면 신선한 호가에서 다음 손절 leg(seq+1, 최대 3회)로 계속 정리한다. 매도 수량은 증명된 순수신 − 매도 체결 합이며 송신 전 거래소 free 잔고로 한 번 더 확인한다.
- **손절 후 재진입 대기 (hk 8790)**: 같은 베뉴·저널 계좌 참조·전략 ID(암)·심볼은 가장 최근 손절 episode에서 증명된 손절 체결을 저널에 처음 기록한 시각부터 24시간 동안 플랜 버전을 넘어 신규 진입을 보류한다(잠금 상수 `stop_cooldown_hours`). 이후 대사나 복구로 최초 관측 시각을 갱신하지 않으며, 결정과 `--dry-run`에 `stop_cooldown`과 종료 시각(`stop_cooldown_until`)을 기록한다. 손절 leg가 `sending`·`uncertain`이면 `stop_cooldown_unknown`으로 신규 진입을 보류한다. 관측 시각 키(`first_stop_fill_observed_at`·`fill_observed_at`)가 없는 hk 8790 이전의 옛 증명 체결 손절 leg는 저널 `meta.recorded_at`을 기준으로 삼는다. 이 기록 시각은 실제 체결 관측보다 수 초 빠를 수 있으며, 시간대 오프셋이 없거나 세 시각 키가 모두 없으면 `stop_cooldown_unknown`이다. 기존 episode의 목표·손절·재시도·만기·대체 취소에는 재진입 대기를 적용하지 않으며, 저널을 읽지 못하면 `stop_cooldown_unknown`을 기록하고 대사와 주문 판단도 저널이 복구될 때까지 기다린다.
- **만기·대체**: 만기는 **working 진입만** 취소한다(목표·손절은 계속). 같은 심볼의 최신 배치에 더 높은 `plan_version`이 있으면 이전 버전은 새 진입을 내지 않고, working 진입은 취소하며(플랜이 더는 그 가격을 말하지 않는다) 목표·손절은 계속된다. 심볼이 최신 배치에 없으면 대체로 보지 않는다.
- **journal과 한 번 송신**: 모든 주문은 `MockStrategyRecorder`(유일한 writer)로 `planned` 기록 → 커밋된 `planned→sending` CAS 승자만 POST → 증거를 `update`로 기록한다. 송신 직전 거래소 잔고 확인(typed no-POST 거부)은 CAS 전에 하며, 거부된 leg는 `planned`로 남아 같은 id로 재개된다. CAS 뒤의 모든 예외는 `uncertain`이고 **재송신하지 않는다**: 다음 실행이 `client_order_id` 조회로만 풀고, 주문이 없으면(`-2013`) 같은 심볼 `myTrades`가 완전하고 이 주문으로 볼 체결이 없을 때만 recorder의 Binance 부재 규칙(`confirm_binance_spot_absence`)이 `rejected`(0 체결)로 종결한다. 401·403·418·429는 leg를 `uncertain`으로 남기고 실행 전체를 중단한다. 재생·재시작은 결정적 id·recorder CAS 때문에 두 번 보내지 않으며 실행 전체는 계좌별 advisory lock 아래 직렬화된다.
- **범위 밖**: 실계좌, Upbit live, 점수·플랜 규칙 변경, 스케줄러 등록, 감축(`reduce`) 플랜 실행, 실현 손익 기록(체결 증거는 leg meta에 있다).
- **테스트**: `tests/services/level_plan_mock_executor/`(`test_core.py` 결정표 · `test_runner.py` 가짜 베뉴·저널 · `test_adapter.py` · `test_gates_and_boundary.py`), `tests/scripts/test_dagu_level_plan_mock_dag.py`.

### Binance 현물 데모 오더블록·FVG 사다리 (hk 8932)

- `python -m scripts.zone_ladder_mock --once|--loop --dry-run|--confirm`은
  `demo-api.binance.com`의 BTCUSDT·ETHUSDT·SOLUSDT·XRPUSDT·BNBUSDT·DOGEUSDT 닫힌
  UTC 1시간 봉에서 `ob-v1`과 `fvg-v1` 매수 후보를 찾는다. 하락 박스는
  `skipped_spot_long_only`로 기록한다. 오더블록은 연구 detector의 확정 스윙 고점과
  ATR 위험 제외를 사용한다. FVG는 확인 봉부터 첫 가격 접촉이 있는 시간봉 직전까지
  닫힌 시간봉의 최고가를 T1로 고정한다(hk 8916). 목표 없음과 박스 윗변 이하 목표는
  `no_target`·`target_not_above_box`로 기록한다. 늦게 시작해 가격이 이미 닿은 후보는
  `contact_before_dispatch`다.
- 계좌별 최대 6개, 종목별 1개 후보를 선점한다. 동시 확인이면 오더블록부터 평가한다.
  초기 명목 300 USDT를 75/75/150 USDT로 박스 위/중간/아래 지정가 GTC 매수에 배분한다.
  가격은 아래 틱, 수량은 아래 LOT_SIZE 격자를 사용하고 주문별 기존 1,000 USDT 상한을
  적용한다. 전체 사다리의 USDT 잔고와 세 주문의 필터를 첫 송신 전에 확인한다.
  BNB는 수수료 자산이기도 하므로 진입 전에 다른 BNB 잔고가 있거나 청산 직전 계좌
  잔고가 후보의 증명된 보유량보다 많으면 해당 송신을 보류한다.
- 손절과 목표의 판정은 닫힌 1분 봉을 시간순으로 읽는다. 매수 첫 체결 분의 T1은
  건너뛰고 초기 손절과 T1이 같은 분에 닿으면 손절을 우선한다. T1에 닿으면
  사다리 취소를 확인하고 그 분 전에 체결한 수량의 절반을 T1 지정가로 낸다.
  절반의 증명된 매도 체결 시각을 기준으로 손절을 매수 평균가로 옮긴다. 그 사이에
  닫힌 분봉은 초기 손절을 사용한다. 체결 증거가 늦게 도착하면 체결 분부터 다시 읽는다.
  절반 수량이 거래소 최소 기준에 못 미치면 사유를 기록하고 초기 손절과 만기를 유지한다.
  T1 신호 분이나 바로 다음 송신 분에 절반 체결이 증명되면 신호 분의 평균가와 T2가
  같이 닿았을 때 평균가 손절을 우선한다. T2는 `평균 + 2 × (T1 − 평균)`이다.
  48시간 만기에 남은 주문을 취소한 뒤 증명된 수량을 정리한다. 손절·만기는
  발화 가격과 최신 최우선 매수호가 중 낮은 가격으로 내림한 IOC 지정가를 쓴다.
  IOC 잔량은 앞 주문의 종결을 확인한 뒤 다음 분에 새 ID로 평가한다.
  마지막 분의 초기 손절을 우선하고, 만기 시 남은 수량에 새 GTC 목표를 내지 않는다.
  청산가와 LOT_SIZE로 계산한 명목이 거래소 최소 주문 금액에 못 미치면 해당 수량과
  가격을 dust 증거로 기록해 후보를 종결한다. 만기까지 분봉이 빠지면
  `gap_minutes`를 남기고 현재 매수호가로 만기 청산을 평가한다.
- 확인 실행은 모든 주문을 조회한 뒤 이전 분의 `stop-<분>`·`expiry-<분>` 매도 중
  기록이 없거나 `planned`인 항목만 즉시 지운다. 조회 실패·송신 불명은 보존한다.
  매도 가능 잔고 부족과 BNB 소유권 보류는 기록 전에 주문을 남기지 않고 사유를 출력한다.
  다른 종목은 계속 처리한다. 보류한 T1·T2를 다시 보내기 전에 밀린 닫힌 분봉에서
  손절·만기를 먼저 확인한다. 목표 주문 보류에는 시한이 없다.
- 손절·만기 첫 보류 분부터 60분 뒤에도 부족하면 소유권 검사를 통과한 가용량을
  증명된 잔량 한도에서 LOT_SIZE로 내린다. 최소 수량·금액을 충족하면 기존 선점과 IOC로
  매도하고 잔량 정리까지 최초 보류 분을 유지한다. 전량 주문이 접수되면 시각을 지운다.
  거래소 거절은 시각을 보존한다. 같은 분의 `planned` 주문은 수량을 바꾸지 않고 다음 분에
  새 ID로 잔량을 평가한다.
  매도할 수 없으면 `exit_unfunded`로 종결하고 잔량·사유·현재 매수호가를 dust로 남긴다.
  보고서는 상태를 집계하고 순R이 없는 이 후보를 평균에서 뺀다.
- 송신은 `ZONE_LADDER_MOCK_ENABLED`가 정확히 `true`이고 기존
  `BINANCE_SPOT_DEMO_ENABLED`, `MOCK_STRATEGY_ENABLED`, 데모 호스트와 예상 fingerprint,
  실행별 `--confirm`이 모두 필요하다. `--dry-run`(기본)은 공개 시세와 마지막 저널 증거를
  읽고 결정을 출력한다. `review.zone_ladder_mock_candidates`는 후보·결정·결과를,
  `MockStrategyRecorder`는 계좌 advisory lock과 주문별 CAS 선점을 담당한다.
  계좌 잠금은 `account_lock`의 선택적 bounded wait를 쓴다: 최대 40초(Dagu 55초
  제한 안), 0.05→0.5초 backoff로 계좌별 **세션 단위** advisory lock
  (`pg_try_advisory_lock`, 전용 연결에서 잡은 직후 커밋한다 — 트랜잭션 단위
  잠금이 아니라 패스 내내 `idle in transaction`에 머물지 않으므로 서버의
  `idle_in_transaction_session_timeout`이 백엔드를 죽여 잠금을 조용히 풀지
  못한다)을 재시도하고 시도마다 새 잠금·연결을 쓴다. 해제는 unlock이 증명되지
  않으면 백엔드를 버려(풀에 반납하지 않고) 잠금이 함께 사라지게 한다.
  대기 초과는 `account busy`로 종료 코드 1을 반환한다. POST 전에 선점을 커밋하며
  송신 결과가 불명확하면 주문 조회로만 대사한다.
  일치하는 POST 응답의 주문번호를 기록한다. `-2013` 단독으로는 예약을 풀지 않는다.
  선점 후 300초가 지났고 `myTrades` 전 구간에 해당 주문으로 볼 수 있는 체결이
  없을 때만 미접수로 종결한다. 같은 후보의 입증된 다른 주문과 반대 방향 체결은 이
  판정에서 제외한다. T1/T2 미접수는 같은 ID를 재사용하지 않는다. 만기에 주문 식별이
  입증된 미체결 주문은 체결 수량이 미확정이어도 취소하고, 미확정 예약을 유지한다.
  체결과 매수·매도 기초자산 수수료는
  주문 조회와 해당 주문의 완전한 `myTrades`로 확인한다. 401/403/418/429는 실행을 중단한다.
- `--report`는 1h 전진 결과와 hk 8862·8916의 1h/4h 시험 수치를 팔별로 출력한다.
  데모 순R은 실제 매수·매도 명목에 연구의 편도 0.1% 비용을 적용하고 계획된 사다리의
  손절 위험으로 나눈다. 거래소 최소 미달 잔량은 기록한 가격과 모형 비용으로 평가한다.
  연구 재현 순R은 후보의 48시간 분봉을 기존 연구 시뮬레이터에 넣어 계산한다.
  두 순R을 모두 구한 후보만 비교 평균에 포함하며, 빠진 분봉의 연구 재생은 이후 다시 평가한다. 데모의 시간 우선순위·호가·부분 체결은 연구의 분봉 가정 체결가와 다를 수 있다.
  후보의 48시간 봉 접촉은 연구 상태 함수로 기록한다. Dagu 매분 사본은
  `deploy/dagu/at-zone-ladder-mock/`에 있다.

### E1 미국 레벨 플랜 — Alpaca paper (hk 8795)

- 저장된 `us`·`mock` 플랜의 최신 활성 버전만 `alpaca_paper` v3 인텐트로 발급한다. 매수와 감축의 목표·손절에 같은 플랜·계좌 결속을 쓴다. 전략 `level_plan.<rule_version>.e1_alpaca`가 레지스트리에서 `us`의 `mock_running`이어야 하며 발급, 예약, 송신에서 확인한다.
- 정수 주와 USD 센트만 허용한다. 매수 발급은 계좌 buying power와 기존 예약을 사용하고, 감축은 같은 계좌·전략의 증명된 순체결과 브로커 매도 가능 수량으로 한정한다. 플랜 만료와 XNYS 세션 끝 중 빠른 시각에 권한이 끝난다.
- 기존 paper URL·예상 계좌·자동 송신 플래그와 E1 호출별 confirm을 모두 확인한다. 기존 Alpaca 지정가 어댑터로 송신한다. 진입·손절은 DAY이고 시세가 필요한 주문은 IEX 시간대 제한을 적용한다. 정규장에 미리 거는 목표는 GTC, 프리·애프터의 지정가는 DAY이며 `extended_hours=true`를 사용한다.
- E1 자식과 `MockStrategyRecorder` claim을 각각 커밋하고 공유 paper 계좌 잠금 안에서 한 번만 POST한다. 응답이 불명확하면 같은 client order ID로 조회만 한다. 주문과 FILL activity가 일치할 때만 체결을 기록하고, 정확한 주문 조회 HTTP 404만 미확정 무주문을 증명한다. Alpaca 원장 기록은 서비스 계층을 경유한다.
- 인텐트·체결 GET은 커밋된 증거를 읽는다. 확인 헤더를 검증한 레벨 플랜 발급 POST에서 이전 주문을 대사하며, 감축의 보유량 산정 전에 paper 저널을 갱신한다. 미선점 `sending` 자식은 생성 후 1분 이상 지나고 송신과 같은 플랜 잠금 아래 claim 부재를 다시 확인한 경우에만 `not_sent`로 종결한다.
- 전환할 때 설계 세션은 기존 미국 실행기와 E1의 대상 플랜이 겹치지 않음을 확인한다. 같은 배치를 두 실행기가 읽는 경우 기존 실행기의 신규 송신을 먼저 멈추고 잔여 주문·포지션을 기존 귀속으로 대사한다. 기존 paper 포지션을 E1 전략 소유로 간주하지 않는다.

### 레벨 플랜 모의 실행기 — Alpaca paper, 미국 세션 (hk 8212)

hk 8211 실행기에 두 번째 베뉴를 더한다: `scripts/level_plan_mock_executor.py --venue alpaca_paper [--arm price_only|full_score|both] [--once] [--dry-run|--confirm]`. 같은 결정 코어(`core`)·journal·runner를 쓰고 베뉴 코드는 `VenueAdapter` 뒤에만 있다(`app/services/level_plan_mock_executor/alpaca_adapter.py`). 🔴 코어 규칙은 바뀌지 않았다. 모의 전용이다: Alpaca **paper** 엔드포인트와 모의 journal만 닿고 실계좌 브로커·주문·승인·MCP·라우터 모듈은 import하지 않는다(정적 AST 테스트와 새 인터프리터 `sys.modules` 검사가 hk 8211 것을 그대로 쓰며 허용 목록에는 Alpaca paper 모듈만 더했다). 스케줄러 등록 없음(`deploy/dagu/at-level-plan-mock/at-level-plan-mock-us.yaml`은 미등록 사본: 평일 04:00–19:59 ET 매분, 호가 기반 주문은 위 IEX 시간대에만 시작).

- **손절 후 재진입 대기 (hk 8790)**: Binance spot demo 절의 공통 24시간 규칙을 랭킹 암과 진입 방식 A/B의 각 암에 독립적으로 적용한다.
- **플랜 시장**: 최신 `us` 배치(세션 `us_pre`·`us_regular`·`us_post`, venue `US`)만 읽는다(`read_us_plans`). `us_day`는 Alpaca 세션이 없어 범위 밖이며 읽지 않는다. 플랜은 읽기 전용 `read_current_v2`로만 읽는다.
- **게이트(전부 DB·네트워크 전에 거부)**: `LEVEL_PLAN_MOCK_EXECUTOR_ENABLED` 정확히 `"true"` AND 기존 Alpaca paper 게이트(`MOCK_STRATEGY_US_ENABLED` AND `ALPACA_PAPER_AUTOMATED_SUBMIT_ENABLED`, 정확한 paper URL `https://paper-api.alpaca.markets`, 예상 계좌 suffix 둘 — 전부 `UsPaperBroker` 생성자의 기존 검사) AND 호출별 `--confirm`. `--dry-run`(기본)도 같은 env 게이트가 필요하고 `--confirm`만 없어도 된다. dry-run은 플랜·저널·시세를 읽기만 하고 아무것도 쓰거나 보내지 않는다. 계좌 조회(`ACTIVE` 확인과 journal 계좌 참조 계산)는 dry-run에도 필요한 읽기이고, `trading_blocked`/`account_blocked` 거부는 `--confirm` 실행에서 한다.
- **잠금 상수**: hk 8211의 `LOCKED_LIMITS`(진입 명목 상한 1,000 — 이 베뉴에서는 플랜 통화인 USD, 실행당 새 진입 5건, 손절 시도 3회)를 그대로 쓴다. 올리려면 새 운영자 결정이다.
- **주문 형태**: 정수 주 수량(플랜 수량을 내림하고 1주 미만이면 `below_venue_minimum`으로 보내지 않는다, 올림 금지). 진입·손절은 지정가 `day`이고 정규장 밖(`us_pre`·`us_post`)은 hk 6497 계약대로 `extended_hours=true`를 싣는다(정규장은 싣지 않는다). 🔴 **목표는 지정가 `gtc`이고 `extended_hours`가 없다**: DAY 목표는 종가에 취소되는데 코어는 episode당 목표를 하나만 내므로(`target is None`) 다시 걸 수 없다. 목표는 호가가 아니라 증명된 체결을 따르므로 세션·호가 승인 없이 어느 시각이든 나가며(닫힌 시장이면 개장까지 큐), 만기 후에도 코어 규칙대로 취소되지 않는다. 진입·손절의 DAY 만료는 코어가 이미 다룬다(진입은 episode당 하나, 손절은 최대 3회 재시도). 호가 단위는 1달러 이상 0.01, 미만 0.0001이며 목표는 올림·진입(플랜 가격)과 손절은 내림이다. 세션은 송신 시각의 XNYS 달력(04:00 ET–개장 / 개장–폐장 / 폐장–20:00 ET)에서 정하고 닫혀 있으면 `us_session_closed`로 송신하지 않는다. 🔴 조기 폐장일(폐장이 16:00 ET 전, 예: 추수감사절 다음 금요일)에는 Alpaca에 애프터아워가 없으므로 `us_post`를 만들지 않는다.
- **진입 스타일(hk 8323)**: Alpaca paper와 KIS mock은 UTF-8 `market|symbol|plan_version`의 SHA-256 첫 바이트가 짝수면 `passive`(기존 플랜 지정가), 홀수면 `marketable`(매수 상한 이하의 현재 최우선 매도호가를 지정가로 사용, 상한 초과 시 `ask_above_cap`으로 다음 실행에 재평가)로 배정하고 entry의 `meta.order_style`에 기록한다. 비교 보고서는 계좌·랭킹 암별 episode를 진입 스타일로 묶어 송신·체결·체결률·플랜 가격 대비 평균 bp·청산 완료·시장별 기존 모형 비용 적용 순손익을 표시하며 스타일 기록이 없는 진입은 `passive`로 집계한다.
- **시세**: Alpaca 데이터 API의 최신 IEX 호가(`/v2/stocks/{symbol}/quotes/latest?feed=iex`, 읽기 전용 GET, 숫자는 JSON 부동소수가 아니라 `Decimal`로 읽는다). 🔴 **IEX 호가 시간대 08:00–17:00 ET만 쓴다**: 이 베뉴의 유일한 시세원은 IEX이고 IEX는 그 시간에만 거래한다. 그 밖 시각의 호가는 `ValueError`로 거부되어 `quote_unavailable`(holds)이다 — 그래서 04:00–08:00·17:00–20:00 ET에는 호가 기반 진입·손절이 시작되지 않는다(Alpaca paper는 04:00–20:00 주문을 받지만 호가 없이 보내지 않는다). 만기 취소·증거 대사는 호가 없이도 돈다. 관측 시각은 호가의 거래소 타임스탬프이고 세션 라벨은 그 시각에서 정한다 — 그래서 플랜 세션과 다른 세션의 호가, 5초(플랜 `max_quote_age_seconds`)보다 오래된 호가, 한쪽 호가가 0인 호가는 주문을 시작하지 못한다(`quote_other_session`/`quote_stale`). IEX는 얇은 종목에서 호가 갱신이 드물어 `quote_stale`이 흔할 수 있다(추측으로 채우지 않는다). 매수호가 잔량은 라운드 랏 단위라 `bid_depth`는 비워 둔다(진입·목표·손절 규칙은 잔량을 쓰지 않는다).
- **송신 전 확인(typed no-POST, claim 전)**: env 게이트·(진입·손절) 세션이 열려 있음·**승인한 호가가 아직 유효함** — 호가는 거래소 타임스탬프가 읽은 시점에 5초 이내일 때만 승인하고(오래된 호가나 한쪽 호가는 이전 승인을 지운다) 승인은 그 종목의 마지막 승인 호가를 읽은 세션이 지금 세션과 같고 읽은 지 10초 이내일 때만 유효하며 이 확인은 모든 읽기 뒤 **마지막에** 한다(아니면 `no_authorizing_quote`/`session_changed_since_quote`/`quote_authorization_expired`, 예: 정규장 호가로 선택한 진입이 16:00 ET 직후 extended-hours 주문으로 나가지 않는다)·정규장이면 신선한 paper 시계가 열림·계좌 `ACTIVE`·`trading_blocked`/`account_blocked` 필드가 응답에 **존재**하고 둘 다 거짓·자산 거래 가능이다. 공유 netted 계좌이므로(운영자 결정 `decision/2026-12-03/at-parallel-horizon-experiments`, ESC 742990 B: 새 계좌 없음) 🔴 **수량·청산은 이 실행기 자신의 journal 체결(client id 접두 `lpm-`)에서만 정하고 계좌 전체 포지션은 읽지 않는다.** 매수는 API가 거른 열린 주문 조회(`GET /v2/orders?status=open&symbols=<심볼>&side=sell`, 응답이 JSON 목록이 아니면 빈 장부 증명이 아니라 오류)에서 매도 주문이 하나라도 있으면 `opposite_open_order`(ROB-1474 숏이 걸려 있으면 그 숏을 덮지 않는다; 유일한 예외는 아래 진입 방식 A/B의 형제 목표 매도다)이고 buying power ≥ 수량×가격이어야 한다. ROB-1474 `UsPaperBroker.eligible`도 새 숏 전에 같은 방식(`side=buy`)으로 열린 매수를 **포지션 읽기보다 먼저** 조회한다. 현금은 `cash:USD` 표지로만 읽는다(`USD` 티커를 현금으로 읽지 않는다). `place_limit`는 POST 직전에 진입·손절의 세션 일치를 다시 확인한다(나이는 다시 보지 않는다). 거부된 leg는 `planned`로 남아 같은 id로 재개된다. 진입·손절은 호가 시간대(08:00–17:00 ET)의 벽시계 경계도 모든 읽기 뒤 claim 전 확인 끝에서 거르고 POST 직전에 다시 확인한다(`outside_iex_quote_window`, 행은 `planned`로 남고 시도를 쓰지 않는다). claim 뒤 이 재확인이 거부하면(POST 이전임이 증명됨) runner는 leg를 `uncertain`이 아니라 `rejected`(`no_order_proven`, 0 체결)로 기록한다 — 손절은 다음 순번 id로 다시 시도되며 이 증명된 미송신 행은 손절 시도 예산(3회)을 쓰지 않는다(코어는 `no_order` 행을 세지 않으며 영구 상한이 없다 — 대신 runner가 실행마다 한 번만 다시 시도하는 냉각이다) 진입은 코어 규칙상 episode당 하나라 그 버전에서는 다시 열리지 않는다(좁은 경계 창, 코어 변경은 hk 8238). ROB-1474 `UsPaperBroker.eligible`도 같은 이유로 열린 매수 주문이 있는 심볼의 새 숏을 거부한다.
- **한 번 송신**: 모든 주문은 `MockStrategyRecorder`로 `planned` 기록 → 커밋된 `planned→sending` CAS 승자만 POST → 증거를 `update`로 기록하며 `client_order_id`는 결정적이다(hk 8211과 같은 형식, 입력에 venue·arm이 들고 **Alpaca는 journal 계좌 참조도 든다** — 계좌가 바뀌어도 이전 계좌의 `planned` 행을 새 계좌가 이어받아 보내지 못한다. Binance id는 그대로다). 추가로 runner는 재사용·claim 전에 행의 `venue`·`account_ref`가 현재 어댑터와 같은지 확인하고 다르면 `journal_row_other_account`로 보내지 않는다. CAS 뒤의 모든 예외는 `uncertain`이고 재송신하지 않는다. 다음 실행이 같은 `client_order_id`로 조회해 **HTTP 404일 때만**(`AlpacaPaperOrderNotFound`) recorder의 `confirm_alpaca_absence`가 `rejected`(0 체결)로 종결한다. 빈 응답·다른 오류는 상태를 유지한다. 401·403·418·429(`AlpacaPaperRequestError.status_code` 포함)는 **어느 단계에서든**(송신 전 확인·대사·취소·규칙 조회·시세) 실행 전체를 중단한다(`RunAborted`, 종료 코드 2): claim 전이면 행은 `planned` 그대로, 송신 뒤면 leg는 `uncertain`으로 남고 다음 후보를 시도하지 않는다.
- **증명된 체결**: 응답 본문의 체결 주장은 근거가 아니다. 주문 조회(`client_order_id`)의 신원(심볼·방향·`limit`·`day`·id·수량·지정가)이 의도와 일치하고, 체결이 있으면 해당 주문의 FILL activity 수량 합이 `filled_qty`와 정확히 같아야 한다. 아니면 leg를 갱신하지 않고 오류로 보고한다. 알 수 없는 주문 상태(`replaced` 포함)는 거부한다. 종결·부분체결·만료 상태에서 누적 체결 수량(`filled_qty`)이 없거나 null이면 0체결이 아니라 증거 부족이라 leg를 종결하지 않고 오류로 보고한다(`new`/`accepted` 등 체결이 있을 수 없는 상태에서만 0). 미국 주식은 수수료가 기초자산으로 빠지지 않으므로 순수신 = 체결 수량이다. 이후 목표·손절·만기·대체 규칙은 hk 8211 코어 그대로다(목표는 진입 종결 후 증명된 포지션, 손절은 목표·진입 취소 후 `min(bid, stop)` 내림 지정가(🔴 취소를 보내기 **전에** 그 leg 행 `meta.stop_cancel`로 손절 트리거를 journal에 남기고(미전송 목표는 손절로 retire되며 `retired_reason="stop"`이 같은 표지다), 취소·대사 중 호가가 사라지거나 회복돼도 손절은 래치된 채 신선한 호가를 기다렸다가 증명된 포지션을 판다), 만기는 working 진입만 취소, 더 높은 `plan_version`은 새 진입 금지·working 진입 취소). 취소는 `client_order_id`로 주문을 조회한 뒤 broker id로 `DELETE`하며 이미 끝난 주문의 404/422는 삼키고 뒤의 조회가 결정한다.
- **계좌 잠금과 journal 공유**: journal 계좌 참조는 ROB-1474 미국 paper 전략과 같다(`alpaca_paper:` + 계좌 id sha256 24자). 실행은 같은 `(venue, account_ref)` advisory lock 아래 직렬화되어 ROB-1474 US 실행과 동시에 돌 수 없다(`paper strategy account already in use`로 거부). journal 읽기는 이 실행기의 leg(`meta.executor="level_plan_mock"`)만 본다.
- **비교 arm(hk 8225)**: Alpaca paper의 `--arm` 기본값은 `both`다. 같은 최신 `us` 플랜 배치와 배치가 가리키는 저장 채점 실행을 사용한다. 각 arm은 배치 안의 활성 매수 플랜 중 자기 순위 상위 5개를 고른다. `full_score`는 저장 `scoring_rank` 순서를 사용한다. `price_only`는 매수 보드의 모멘텀·지지선 거리·RSI·변동성·거래대금·저장된 경우 분봉 등락률(`intraday_move`)의 백분위와 저장 가중치로 같은 가중평균을 계산한다. 모든 arm에 같은 실행 규칙과 잠금 상한을 적용한다. 저장 채점 실행이나 해당 arm의 순위가 없으면 기존 미송신 진입도 보류하고 사유를 기록한다. 주문 대사와 청산은 계속한다.
- **비교 귀속**: `level_plan.v1.full_score`와 `level_plan.v1.price_only`가 계좌 잠금 하나를 공유하며 각 arm은 자기 journal 수량만 사용한다. 공통 종목은 arm별 client ID를 사용해 공통 신호의 실행 비교로 기록한다. 같은 플랜에 상대 arm의 송신 가능한 진입이 있으면 그 평가가 끝난 뒤 새 목표 주문을 처리한다. 종결된 상대 진입은 목표 주문을 지연시키지 않는다. 과거 Alpaca arm의 새 목표 주문도 같은 플랜의 진입 평가 이후에 처리한다. 기존 계획 행의 재개와 한쪽 체결 후 재시작에도 이 순서를 적용한다. 기존 미결 주문, 송신 전 가드 및 계좌 잔고에 따라 한쪽 진입이 거부될 수 있다. full-score 실행은 기존 무표지 및 과거 사용자 지정 arm의 episode를 원래 ID로 별도 대사·취소·청산한다(진입 방식 A/B의 두 책은 여기에 들지 않는다). 이 Alpaca 과거 arm에서는 신규 매수를 송신하지 않으며 과거 journal이 소유한 플랜 버전에는 새 full-score 진입을 내지 않는다.
- **Binance spot**은 현물 배치에 연결된 채점 실행이 없어 기존 단일 실행을 사용하며 `arms not applicable (no scoring run)`을 반환한다. Binance의 `price_only` 요청은 거부한다. Binance의 과거 arm 표지 행은 원래 ID로 대사·취소·청산한다. 표지된 미송신 매수는 송신하지 않으며, 이미 송신된 진입이 없는 플랜에 한해 무표지 실행에서 신규 진입을 평가한다. 두 Dagu 파일은 미등록 사본이며 CLI 기본값을 사용한다. Alpaca 비교 주문이 송신된 뒤에는 두 arm을 대사할 수 있는 이미지로만 롤백한다. 호환되지 않는 digest로 바꿔야 하면 호환 이미지가 복구될 때까지 LEVEL_PLAN_MOCK_EXECUTOR_ENABLED를 끈다. 이 동안 기존 GTC 목표 주문은 paper 브로커에 남아 있으며 실행기는 손절을 관리하지 않는다.
- **비교 보고서**: `python -m scripts.level_plan_arm_report --venue alpaca_paper --from 2026-12-01 --to 2026-12-02`는 읽기 전용이다. UTC 반개구간에서 journal이 처음 관측한 진입 체결 수, 청산 완료 수, 체결가와 편도 5bp 모형 비용으로 계산한 순손익·승률, 구간 끝의 열린 포지션 수 및 full-score에서 price-only를 뺀 차이를 출력한다. 청산은 마지막 청산 체결의 journal 관측 시각으로 귀속한다. 기존 비교 라벨의 미송신 진입을 비교 실행으로 처음 송신할 때 claim과 함께 귀속 표지를 기록한다. 보고서는 그 진입부터 원래 episode의 청산까지 포함하며, 도입 전에 이미 송신한 과거 전략 ID는 집계에서 제외한다.
- **진입 방식 A/B (hk 8466, `decision/2026-12-05/at-dots-board-order-flow` 항목 1)**: `scripts/level_plan_mock_executor.py --venue alpaca_paper --entry-ab [--recovery-line SYMBOL=PRICE ...] [--once|--loop] [--dry-run|--confirm]`. 대상은 최신 `us` 배치의 SPY·QQQ 계획(세션 `us_regular`)뿐이고 `--arm`과 함께 쓰지 않는다. 게이트·잠금 상한·journal writer는 이 절의 것 그대로다. 두 스타일은 각자의 journal arm(`recovery_cross`, `bar_retest`)이라 client id·strategy id(`level_plan.<rule_version>.<style>`)·episode·체결이 섞이지 않는다. 심볼·수량·목표·손절·만기·대체·비용 모형은 같고 청산은 기존 코어다. 스타일·plan version당 진입은 하나다(진입 leg가 `planned`를 벗어나면 끝). 코드는 `entry_ab.py`(순수 신호 규칙)와 `entry_ab_runner.py`다.
  - **회복선**: 계획별 명시 입력(기본값 `buy_max_price`). 첫 기록의 값과 출처(`explicit`|`plan_buy_max_price`)를 두 스타일의 진입 leg `meta`에 저장한다. 같은 plan version에 다른 명시 값이 오면 `recovery_line_conflict`로 두 스타일 모두 보류한다.
  - **A `recovery_cross`**: 한 감시 안의 신선한(≤5초) IEX 호가 두 개(거래소 시각 순증, 간격 150초 이하)에서 매도호가가 선 이하에서 선 초과로 넘어가면 `min(ask, buy_max_price)` 지정가 DAY 매수 하나를 낸다. 처음부터 선 위인 호가는 돌파가 아니다.
  - **B `bar_retest`**: 감시 중에 완결(봉 요청 시점이 봉 종료 + 5초 이후)된 5분 IEX 봉의 종가가 선 초과이고, 그 다음 5분 창 `[봉 종료, +5분)`에 찍힌 신선한 호가의 매수호가가 선 이상이면 플랜 매수 지정가(`buy_limit_price`)로 지정가 DAY 매수 하나를 낸다. 봉은 읽기 전용 `GET /v2/stocks/{symbol}/bars?timeframe=5Min&feed=iex&adjustment=raw`(`t`는 구간 시작)이며 심볼 불일치·다음 페이지·5분 경계 위반·시각 역순·가격 모순은 그 읽기 전체가 오류다.
  - **공통 가드**: 신호가 나도 매도호가 ≤ 무효화가, 매수호가 ≤ 손절가, 명목 상한 초과면 보내지 않는다. 송신 전 확인과 CAS는 다른 leg와 같다. SPY·QQQ는 가격 때문에 명목 상한 1,000 USD 안에서 계획 수량이 1주일 때만 보낼 수 있다.
  - **감시와 재생**: 평가는 XNYS 정규장(조기 폐장 반영) 안에서만 한다. 감시는 150초 이하 간격으로 이어진 실행의 묶음이다. 세션 첫 실행 이전, 또는 150초를 넘는 침묵(재시작·놓친 예약·계좌 잠금 점유) 동안 완결된 신호는 `replay_only`(5분봉 증거, 또는 첫 실행보다 이른 시각의 호가)로 기록만 하고 보내지 않는다. 이후의 새 실시간 신호는 보낼 수 있다. 장 마감 뒤에는 보내지 않는다(조회 도중 마감을 넘긴 실행 포함). 신호는 claim 전에 journal에 남아 중단 뒤에도 같은 신호를 다시 보내지 않는다. 신호가 거절되면(`refused`) 그 신호는 소비되고 이후의 새 신호만 다시 시도한다.
  - **미발생 사유(닫힌 목록)**: `no_cross`·`no_close_above`·`no_retest`·`quote_stale`(구간 안에서 판단에 쓸 신선한 호가나 5분봉을 얻지 못함)·`outside_window`(정규장 안 실행이 한 번도 없음). 실시간 신호가 하나도 없는 세션에 대해 마감 뒤의 실행이 기록한다(대체된 버전 포함, 놓치면 다음 실행). 마지막 5분봉은 마감 뒤에만 완결되므로 사유는 마감 + 5초 이후의 평가에서 그 봉까지 읽고 기록한다. 상태는 진입 leg의 `meta.entry_ab.watches.<ET 날짜>`에만 있고 `MockStrategyRecorder.record_entry_signal_state`가 `planned` 행의 이 키만 쓴다. 마이그레이션은 없다.
  - 🔴 **netting 가드 예외** (설계 세션 결정 2026-12-05, hk 8466 댓글, ESC 754323 답 1). 게이트: 매수의 `opposite_open_order`. 이전: 같은 심볼의 열린 매도가 하나라도 있으면 거부. 이후: **A/B 매수에 한해**, 이 실행기 journal의 **형제 스타일** `target` 매도이고 브로커 주문이 지정가이며 그 지정가가 이번 매수 지정가보다 **엄격히 높을** 때만 제외한다. 이유: 먼저 체결된 스타일의 GTC 목표가 다른 스타일의 매수를 막아 비교가 편향된다. Alpaca의 wash trade 보호는 지정가끼리는 매수가 ≥ 매도가일 때 거부한다([user protection](https://docs.alpaca.markets/docs/user-protection)). 그 밖의 매도(다른 전략, 같거나 낮은 가격, 지정가가 아닌 주문, journal에 없는 주문, 자기 스타일·랭킹 암의 목표, 형제의 손절)는 계속 거부한다. Alpaca paper 전용이며 랭킹 암 실행의 가드는 그대로다.
  - **청산 순서와 소유**: 작업 중인 진입이 있는 책을 먼저 처리해 형제의 걸린 매수를 손절 매도보다 먼저 취소한다. 목표는 같은 실행에서 두 스타일의 진입 평가가 끝난 뒤에 낸다. 랭킹 암 실행은 A/B 책을 대사·청산하지 않으므로 A/B 실행을 멈추면 A/B 포지션의 손절은 관리되지 않는다(GTC 목표만 남는다).
  - **보고서**: `level_plan_arm_report`의 `entry_ab` 블록이 스타일별 세션 수·미발생 사유·미기록 세션·재생 신호·fired·refused·sent·filled·체결률·플랜 매수 지정가 대비 평균 bp·청산(exits)·열린 포지션·편도 5bp 모형 비용 순손익과 계획별 episode(회복선과 출처 포함)를 낸다. A/B 행은 passive/marketable 코호트와 랭킹 암 합계에 들지 않는다.
  - **실행**: 계좌 잠금은 랭킹 암·ROB-1474 US 실행과 같고, 잠금에 밀려 150초 넘게 비면 새 감시다. `--loop` 간격은 150초 미만만 받는다. 스케줄러 등록·Dagu 사본은 없다. 테스트: `tests/services/level_plan_mock_executor/test_entry_ab.py`.
- 🔴 **모의 전용 잔여 위험(문서화된 수용, 운영자 범위 결정 round 6)**: 이 실행기는 다른 전략(ROB-1474 등)의 포지션·leg·티커 변경을 읽거나 추론하지 않는다 — 수량·청산·대사는 자기 journal의 client id만 쓴다. 공유 journal이나 자산 id로 다른 전략의 열린 숏을 찾는 가드는 의도적으로 두지 않았다(검토에서 끝없이 새 경로가 나옴). 따라서 ROB-1474의 숏이 이미 체결·journal된 상태에서 이 실행기의 매수가 나가면 그 숏을 덮어 계좌가 flat이 되고, 이후 ROB-1474의 cover는 같은 방향 포지션 검사에서 거부되며 두 journal의 수량이 어긋날 수 있다(티커 변경 후에도 같다). 또 두 실행기가 한 netted 계좌를 쓰고 브로커 측 잠금이 없으므로 위 열린 주문 조회와 송신 사이의 체결은 막을 수 없다. 최악의 경우는 paper에서 주문이 거절되거나 소량이 과·소 매도되는 것이다(실자금 없음). 이를 막으려고 읽기 순서 가드를 더 쌓지 않는다. 불명확한 송신은 재송신하지 않는다는 규칙은 그대로다. 코어가 episode당 목표를 하나만 내므로 Alpaca가 90일 지난 GTC 목표를 자동 취소하면 남은 수량의 목표가 다시 걸리지 않는다 — 코어 변경이라 hk 8238에 둔다(포지션이 하루에 방치되지는 않는다: 목표는 GTC). 계획 생산자가 `us` 계획에 항상 `us_regular`를 싣는 문제와 계획된 손절의 세션 재검증도 hk 8238이다.
- **범위 밖**: 실계좌, `us_day`, 코어 규칙 변경, 스케줄러 등록, 실현 손익 기록.
- **테스트**: `tests/services/level_plan_mock_executor/`(`test_alpaca_adapter.py` 세션·호가 단위·호가·주문 형태·증거·취소·송신 전 확인 · `test_alpaca_runner.py` 가짜 paper 계좌 위의 실행기: extended-hours 진입·목표·손절·만기·대체·재생·uncertain→404·429 중단·arm · `test_alpaca_gates.py` 게이트 거부가 DB·네트워크 전), `tests/scripts/test_dagu_level_plan_mock_us_dag.py`.

### 레벨 플랜 모의 실행기 — KIS mock KRX (hk 8411)

hk 8211 실행기에 세 번째 베뉴를 더한다: `scripts/level_plan_mock_executor.py --venue kis_mock [--arm price_only|full_score|both] [--once] [--loop] [--dry-run|--confirm]`. 같은 결정 코어(`core`)·journal·runner를 쓰고 베뉴 코드는 `VenueAdapter` 뒤에만 있다(`app/services/level_plan_mock_executor/kis_adapter.py`). 베뉴별 명목 상한과 KIS DAY 목표 주문 교체 정책을 코어에 전달한다. 모의 전용이다: KIS **모의** 계좌와 모의 journal만 닿고 실계좌 주문·승인·E1·라우터는 닿지 않는다. KIS 클라이언트·주문 서비스·DB 읽기는 **함수 안에서** import하므로 실행기 import만으로 브로커·MCP 스택이 로드되지 않는다(정적 AST 테스트가 함수 지역 import와 유일한 주문 송신 호출 `_place_order_impl(is_mock=True, market="kr")`을 고정하고, 새 인터프리터 `sys.modules` 검사는 그 스택이 하나도 로드되지 않음을 고정한다). 스케줄러 등록 없음(`deploy/dagu/at-level-plan-mock/at-level-plan-mock-kr.yaml`은 미등록 사본: 평일 08:55 KST 시작, `--loop --interval 60`, 스텝 제한 15시간 10분 = 다음 날 00:05 KST 종료). 세션 밖 회차는 **manage-only**로 돌아 저널 대사와 만기·대체 취소만 하고 새 주문을 내지 않는다(`manage_only`는 `Place`를 보내지 않고 `hold/manage_only`로 기록) — 기본 `valid_until`이 23:59 KST인 플랜의 만기를 다음 세션까지 미루지 않는다.

- **손절 후 재진입 대기 (hk 8790)**: Binance spot demo 절의 공통 24시간 규칙을 각 전략 암에 독립적으로 적용한다.
- **플랜 시장**: `kr` 시장의 **모의 계좌 플랜 묶음**만 읽는다(`read_account_v2(session, "kr", "kis_mock")`, hk 8051의 `build_level_plans --account kis_mock` 결과). 🔴 같은 시장의 실계좌 묶음은 이 베뉴의 플랜이 아니며 읽지 않는다(행 `account_type=mock`·`mock_only=true`, 세션 `krx_regular`, venue `KRX`). 플랜은 읽기 전용으로만 읽는다.
- **게이트(전부 DB·네트워크 전에 거부)**: `LEVEL_PLAN_MOCK_EXECUTOR_ENABLED` 정확히 `"true"` AND 기존 KIS 모의 설정 게이트(`validate_kis_mock_config()`: `KIS_MOCK_ENABLED`, `KIS_MOCK_APP_KEY`, `KIS_MOCK_APP_SECRET`, `KIS_MOCK_ACCOUNT_NO`) AND 호출별 `--confirm`. `--dry-run`(기본)도 같은 env 게이트가 필요하고 `--confirm`만 없어도 된다. dry-run은 플랜·저널·호가를 읽기만 하고 아무것도 쓰거나 보내지 않는다. 설정 게이트는 어댑터 생성 시점과 송신 전 확인, POST 직전 훅에서 다시 검사한다.
- **세션(닫힌 규칙)**: KRX 정규장 `09:00–15:30 KST`이면서 XKRX 거래일(`regular_session_bounds("kr", date)`)일 때만 진입·손절이 시작된다. 장전·NXT 프리·NXT 애프터·KRX 애프터는 호가를 읽지 않고 어떤 진입·손절도 내지 않는다. 만기·대체 취소는 호가가 필요 없어 그대로 돈다. `--loop`는 세션 밖 회차를 건너뛰고 다음 세션을 기다린다.
- **시세**: KIS 모의 호스트의 KRX 호가(`inquire_orderbook_snapshot(symbol, "J")`, TR `FHKST01010200`, 10단계)만 읽는다. 날짜는 `output1`·`output2` 어느 쪽에 있어도 쓰며, 전일 날짜가 붙은 호가는 오늘로 다시 날짜를 붙이지 않아 신선도에서 거부된다. 🔴 SOR(`UN`)·NXT(`NX`) 호가는 이 베뉴에서 절대 읽지 않는다(주문 라우팅도 KRX 정규장 하나다). 호가의 관측 시각은 **브로커의 호가 시각**(`aspr_acpt_hour` + `stck_bsop_date`, 날짜가 없으면 응답의 KST 날짜, 응답보다 2초 넘게 앞서면 시각 없음)이다. 양쪽 호가가 모두 있어야 하고, 점유된 레벨이 잘못됐거나(`invalid_level`) 교차·잠김(`crossed_book`)이거나 시각이 없으면(`no_book_time`) 그 읽기는 호가가 아니다. 신선도·세션·거래소 판정은 코어의 `quote_stale`·`quote_other_session`·`quote_other_venue`가 그대로 하며(플랜의 `max_quote_age_seconds` = 5초), 어댑터는 진입 호가를 종목별로 기억한다. 나이 기준은 하나다(hk 8683): 코어는 플랜의 `max_quote_age_seconds`를 5초 상한(`core.QUOTE_AGE_CEILING` = `trigger_rules.QUOTE_MAX_AGE_SECONDS` = 어댑터 `QUOTE_MAX_AGE`)으로 잘라 쓰므로, 플랜이 더 늦은 호가를 허용해도 어댑터가 승인하지 않을 호가로 진입을 계획하지 않는다. 호가를 읽고 사전 송신 확인(`send_preflight`)까지 걸린 시간 때문에 승인이 만료됐으면(`quote_authorization_expired`) 송신 확인이 같은 종목의 호가를 한 번 다시 읽어 지금 시각 기준으로 판정한다(그 호가가 5초 안이어야 승인, 낡았으면 `no_authorizing_quote`, 읽기 실패는 `preflight_unreadable:<클래스>`). 5초 상한은 그대로다. 실행 보고서는 암(arm)마다 닫힌 필드 `preflight_refusals`(사유별 사전 송신 거부 건수)를 싣고, claim 뒤 주문 서비스가 막은 송신(`pre_dispatch_refused`)은 서비스의 사유 코드(`reason_codes` 또는 `error` 앞 120자)를 저널 `meta.refusal_detail`과 결정 기록의 `refusal_detail`에 남긴다(이전에는 사유가 `place_not_created`로 사라졌다). 주문 서비스의 느린 검증·귀속 커밋 뒤 **POST 직전 훅**은 KRX 호가를 다시 읽고, 브로커 시각 기준 5초 이내·정규장·매도호가가 주문 지정가 이하여야 송신을 허용한다. VTS 게이트가 같은 훅을 반복하면 이 조건을 이미 통과한 신선한 호가를 재사용하며, 만료 시 다시 읽는다. 거부는 서비스의 `PreSendFreshnessError`로 처리한다.
- **주문 형태**: 정수 주 수량(플랜 수량을 내림, 1주 미만이면 `below_venue_minimum`으로 보내지 않는다), KRX 호가 단위(`app/mcp_server/tick_size`, 종목 분류는 `kr_symbol_universe.security_type` 읽기 — 모르면 주식 표)로 진입·손절은 내림, 목표는 올림, 지정가 DAY 하나뿐이다. 시장가 주문은 만들지 않는다.
- **잠금 상수**: hk 8211의 `LOCKED_LIMITS`(실행당 새 진입 5건, 손절 시도 3회)에 이 베뉴의 진입 명목 상한 `max_order_notional_krw` = **5,000,000 KRW**를 쓴다. 🔴 hk 8211의 1,000은 플랜 통화 단위(USDT/USD) 상한이라 KRW 주문에서는 수 달러에 해당해 모든 KR 주문을 막는다. 그래서 KRW 베뉴는 KIS 모의 실행 셸의 잠금 단일 주문 상한(`app/services/kis_mock_runner/envelope.py` `HardEnvelope.max_single_notional_krw`)을 그대로 쓰고, 테스트가 두 값을 같게 고정한다. 이 상한은 주문당이며 실행당 상한이 아니다. 올리려면 새 운영자 결정이다.
- **귀속(hard-rule 7)**: 주문은 기존 kis_mock 주문 서비스(`order_execution._place_order_impl(is_mock=True, market="kr")`)로만 나간다. 그 서비스가 신호 행(`review.kis_mock_signal_ledger`)을 브로커 POST **전에** 커밋하고 송신 예약(`order_send_intents`, `account_scope='kis_mock'`)을 잡는다. `strategy`는 journal과 같은 값 `level_plan.<rule_version>[.<arm>]`이며 placeholder가 아니다(arm이 없으면 `level_plan.level-plan-v2-rule-1`, arm이 있으면 접미사). 전략이 비었거나 `level_plan.` 접두사가 아니면 어댑터가 POST 전에 거부한다. 귀속·예약 실패(`attribution_required`·`signal_record_unavailable`·`send_intent_unavailable`·`placeholder_strategy`)는 **증명된 미전송**으로 leg를 `rejected`(0 체결, `no_order_proven`)로 닫고 다시 보내지 않는다. 주문 서비스의 송신 결과 추적기(`send_outcome`)가 `not_created`를 증명한 `success=false`(검증 거부·비5xx 제공자 거절)도 증명된 미전송으로 같은 거절 경로를 탄다. 그 밖의 `success=false`·5xx·예외는 POST 뒤 실패일 수 있으므로 `uncertain`이다.
- **journal**: `MockStrategyRecorder`(유일한 writer)가 `venue='kis_mock'` 행을 쓴다(마이그레이션 `20261204_hk8411_kis_mock_venue`가 `review.mock_strategy_orders.venue` CHECK에 `kis_mock`을 더한다; 그 밖의 열·그랜트·트리거 변경 없음, downgrade는 `kis_mock` 행이 있으면 거부). `planned` 기록 → 커밋된 `planned→sending` CAS 승자만 POST → 증거 기록. 마이그레이션은 CHECK를 `NOT VALID`로 추가하고 다음 리비전(`20261204_hk8411_venue_val`)이 별도 트랜잭션에서 검증한다. 기존 venue CHECK는 원문 SQL이 아니라 카탈로그 의미(제약이 `venue`와 `alpaca_paper`를 포함)로 찾고, 정확히 하나가 아니면 중단한다 — PostgreSQL이 `venue IN (...)`을 `venue = ANY (...)`로 되돌려 쓰기 때문이다.

- `client_order_id`는 결정적이며 **계좌 참조를 포함**한다(`bind_account_to_client_id`, 계좌 참조는 `derive_account_ref("kis_mock", KIS_MOCK_ACCOUNT_NO, secret=SECRET_KEY)`; 설정에서 계좌를 식별할 수 없으면 기동 거부). 재사용·claim 전에 행의 `venue`·`account_ref`가 현재 어댑터와 같은지 확인한다.
- **체결 증거**: `client_order_id`(= `correlation_id`)로 조회한 `review.kis_mock_order_ledger`가 주문번호와 KST 주문일을 결속한다. 같은 주문의 in-effect `execution_ledger` 행(`kis`, `mock`, `equity_kr`, `KRW`)에서는 가장 큰 단일 WebSocket 통지와 권위 누적 행 중 큰 수량을 하한으로 읽는다. 통지는 합산하지 않는다. 주문 송신 응답은 체결 증거로 쓰지 않는다. 원장 행이 없으면 `KisMockOrderNotFound`이며 부재를 증명하지 않는다. 결과가 불명확한 leg는 재송신하지 않는다.
- **KIS 일별 주문 이력**: 진입·목표·손절 모두 원 주문번호와 KST 주문일로 범위를 지정해 모의 주문 이력을 완전히 읽는다. 주문번호·날짜·종목·방향·주문 수량·지정가가 정확히 일치하는 행의 누적 체결 수량과 평균 체결가를 읽기 전용 브로커 증거로 사용한다. 이 실행기는 체결 원장에 쓰지 않는다. 원장 하한보다 작은 누적 수량이나 상충하는 주문 행은 오류다. 제공자가 증명한 거절은 0 체결로 닫는다. 당일 원장 하한이 주문 전량을 증명하면 종결할 수 있다. 전 거래일 주문은 주문일 경과만으로 종결하지 않으며 해당 일별 주문 행에 잔량 0 또는 미체결분을 설명하는 취소·만료 증거가 있어야 한다. 빈 이력이나 확인되지 않은 종결은 아래 잔고 증거·오래된 leg 규칙이 증명하지 않는 한 미확정으로 남는다. 확인된 취소 또는 전 거래일 주문의 최종 증거가 없으면 `KisMockFinalFillUnproven`이 보고되며, 오류는 해당 client order ID를 포함한다. 다른 leg의 대사는 계속하며, 이 주문에 의존하는 매도는 종결이 증명될 때까지 대기한다. 동일한 이력 행이 페이지에 반복되면 하나로 처리한다.
- **전일 DAY 주문의 추론 종료 (hk 8684, 설계 세션 결정)**: 완전한 일별 주문 이력 읽기가 원주문과 정확히 일치하는 행(같은 `ord_dt`·`odno`·`pdno`·방향·수량·지정가, 누적 체결 수량이 정수이고 원장 하한 이상, 취소·거부 수량이 모순 없음)을 보이는데 잔량·취소·만료 표지가 없고 주문일이 오늘보다 앞서면, KRX DAY 주문은 세션을 넘기지 못하므로 종결로 본다. 체결 수량과 평균가는 그 행의 값이고, 미체결분은 만료(`EXPIRED`, 체결이 없으면 저널 상태 `canceled`)다. 판정 근거는 leg 메타 `evidence_basis="prior_day_day_order_inference"`(브로커의 직접 진술이 아니라 추론)로 남긴다. 이력이 불완전·없음·모호하거나 원장과 모순이면 종전처럼 미증명이다(추측하지 않는다). 같은 날 주문에는 적용하지 않는다.
- **일별 이력이 비었을 때의 잔고 증거 (hk 8682)**: VTS 일별 주문조회(`VTTC8001R`)는 이 계좌에서 주문일·종목·주문번호 필터와 무관하게, 오늘 낸 주문까지 포함해 `msg_cd=70070000`(조회할 내역 없음)과 0행을 돌려주고 `execution_ledger`의 kis/mock 행도 적재되지 않는다(2026-12-11 pi 읽기 전용 확인). 이력이 정확히 0행일 때(불일치하는 행이 있으면 해당 없음)에 한해 완전한 모의 잔고(`complete=True`)의 종목별 `thdt_buyqty`(오늘)·`bfdy_buy_qty`(직전 XKRX 세션)를 매수 체결 증거로 쓴다. 조건: 매수 주문, 주문일이 오늘 또는 직전 XKRX 세션, 그 종목·그 주문일의 거부되지 않은 모의 원장 매수 주문이 이 주문 하나뿐이고 그날 이후 매도 주문이 없으며, 매수 수량이 주문 수량 이하의 정수이고 원장 하한 이상. 체결 수량은 그 수량이고 평균가는 보유 수량이 체결 수량과 같을 때만 `pchs_avg_pric`, 아니면 지정가(보수적)다. 잔고에 종목이 없고 주문이 전일이면 체결 0으로 만료한다. 오늘 주문은 전량 체결일 때만 종결이고 부분 체결은 작업 중이다. 근거는 `evidence_basis="balance_inference"`다. 잔고의 당일/전일 열은 KRX 영업일을 따르므로 오늘이 거래일이고 정규장이 이미 열린 뒤에만 쓴다(개장 전·휴장일은 롤오버를 검증하지 못하므로 미증명). 잔고·원장 읽기 실패, 불완전한 잔고, 같은 날 둘 이상의 주문, 그 이전 거래일의 주문은 미증명이다.
- **매도 leg 의 잔고 증거 (hk 8682)**: 송신 전 잔고 기록(hk 9179)이 **없는** leg 는, 일별 이력이 0행일 때 매도(목표·손절)의 체결을 다음으로 판정한다. 체결은 **실행기 자신의 증명된 포지션**(저널의 증명된 매수 − 증명된 매도, 모든 arm·plan version, 판정 대상 leg 제외)에서 완전한 잔고의 보유 수량을 뺀 감소분이며 0 이상 주문 수량 이하의 정수여야 한다. 조건: 그 종목의 다른 저널 leg 가 모두 종결(또는 미전송 `planned`)이고, 그날 거부되지 않은 모의 원장 매도 주문이 이 주문 하나뿐이며, 이후 거래일 주문이 없고, 같은 날의 다른 원장 주문은 종결된 저널 leg 의 것이고, 주문일이 오늘 또는 직전 XKRX 세션이며 정규장이 이미 열렸다. 잔고에 종목 행이 남아 있으면 그날의 매도 수량 열(`thdt_sll_qty`·`bfdy_sll_qty`)이 감소분과 같아야 한다(열이 없으면 미증명 — 남은 보유에는 실행기가 증명하지 않은 옛 주문의 주식이 섞일 수 있고 그러면 감소분이 체결을 적게 센다). 매도가는 잔고가 말하지 않으므로 지정가(보수적)다. 오늘 주문은 전량일 때만 종결, 전일 주문의 미체결분은 만료다. 근거는 `balance_inference`다. 🔴 **읽기 순서**: 잔고를 먼저 읽고 그 뒤에 주문 목록을 읽는다. 목록은 모의 원장 행에 **원장 행이 아직 없는 신호 행**(`review.kis_mock_signal_ledger`, `decision='order'`, 송신 전에 커밋됨 = 송신 중·응답 없음)을 더한 것이며 종결된 저널 leg 와 판정 대상 leg 의 신호는 뺀다. 그래서 잔고에 반영될 수 있는 주문은 모두 목록에 보인다(매수 잔고 증거도 같다). 이미 저널에 기록한 체결 수량보다 낮게 답하지 않는다 — 나중 읽기가 증명을 반복하지 못하면 그 수량을 가진 작업 중 증거로 남는다. 같은 날 작업 중 주문의 일별 이력 읽기가 실패하면(401·403·418·429 는 실행 중단) `read_failed` 를 남기고 작업 중 증거로 답해 손절 판정·취소가 계속되게 한다. 종결 증거가 필요한 leg 는 종전대로 오류다. 잔고·주문 목록 읽기의 401·403·418·429 는 미증명으로 삼키지 않고 실행을 중단한다. KIS 주문번호는 날짜를 넘어 재사용되므로 저널 leg 를 다른 주문·이력 행과 맞출 때는 주문번호와 함께 KST 송신일이 같아야 한다.
- **송신 직전 잔고 기록 (hk 9179)**: 매도(목표·손절) leg 는 송신 전에 완전한 모의 잔고를 읽는다(`send_preflight`, claim 전). 읽기가 실패(`preflight_unreadable:<클래스>`)하거나 불완전(`pre_send_balance_incomplete`)하면 보내지 않고 leg 는 `planned` 로 남아 다음 회차에 다시 시도한다(401·403·418·429 는 실행 중단). 손절 매도에도 같으므로 잔고를 읽지 못하는 동안에는 손절도 나가지 않는다. 읽은 값(종목 보유 수량 — 행이 없으면 0, 완전 여부, 읽은 시각: `pre_send_hold_qty`·`pre_send_balance_complete`·`pre_send_balance_at`)은 `planned→sending` CAS(`MockStrategyRecorder.claim`)가 leg 메타에 **같은 트랜잭션**으로 커밋하므로 브로커 호출 전에 남는다(CAS 뒤의 별도 쓰기는 실패하면 leg 를 `sending` 에 묶는다). 매수 leg 에는 이 확인이 없다.
- **기록이 있는 매도 leg 의 증거 (hk 9179)**: 일별 이력이 0행일 때, 기록이 있는 leg 는 그 기록만으로 판정하고 위 hk 8682 규칙으로 내려가지 않는다(읽을 수 없는 기록은 미증명). 잔고 수량 열은 KIS 공식 샘플 [`inquire_balance/chk_inquire_balance.py`](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_balance/chk_inquire_balance.py) 의 `thdt_sll_qty`(금일매도수량)·`bfdy_sll_qty`(전일매도수량)다. 조건: 완전한 잔고 읽기, 기록일 = 주문일, 주문일이 오늘(정규장 개장 뒤) 또는 직전 XKRX 세션, 그 종목의 거부되지 않은 모의 매도(원장 행 + 원장 없는 신호 행)가 주문일 이후 이 주문 하나뿐이고 이후 거래일 주문이 없다. 체결 수량 = 기록 보유 − 현재 보유이며 0 이상 주문 수량 이하의 정수다. 잔고에 종목 행이 남아 있으면 그날의 매도 수량 열(오늘 `thdt_sll_qty`, 직전 세션 `bfdy_sll_qty`)이 이 값과 같아야 한다(열이 없으면 미증명). 종목 행이 없으면(KIS 잔고 읽기는 보유 0 행을 버린다) 기록 보유가 주문 수량과 정확히 같을 때만 전량 체결이다. 원장 `holdings_baseline_qty` 가 있으면 기록 보유와 같아야 한다(다르면 송신 전 두 읽기가 어긋난 것이라 미증명). 가격은 지정가(보수적), 근거 `balance_inference`. 오늘 주문은 전량일 때만 종결(부분은 작업 중), 직전 세션 주문의 미체결분은 만료다. 다른 저널 leg 가 작업 중이어도 막지 않는다(기록 뒤의 매수는 감소분과 매도 수량 열을 어긋나게 한다). 같은 날 같은 종목을 두 arm 이 각각 팔면 '하나뿐인 매도' 조건 때문에 둘 다 미증명이다.
- **미확정 매도 leg 정리 레버 (hk 9179)**: `python -m scripts.kis_mock_sell_leg_resolve [--legs CLIENT_ORDER_ID ...] [--commit]`. 대상은 이 모의 계좌의 미확정(`sending`·`uncertain`·`accepted`·`partially_filled`) 매도 leg 전부 또는 지정한 leg 다. 미리보기와 `--commit` 모두 저널·원장을 읽으므로 DB 세션(`DATABASE_URL`)이 필요하다. 기본은 미리보기(쓰기 0)이고 `--commit` 은 계좌 잠금 아래 `MockStrategyRecorder.update` 만 쓴다. 주문·취소를 보내지 않는다(어댑터를 `confirm=False` 로 만든다). 게이트는 실행기와 같다(`LEVEL_PLAN_MOCK_EXECUTOR_ENABLED`, KIS 모의 설정). 근거는 저널, 모의 주문 원장, 완전한 잔고 읽기뿐이다. 공통 조건: 원장 행과 주문번호가 있고, 주문일이 오늘보다 앞서며(DAY 주문은 끝났다), 오늘의 KRX 정규장이 이미 열렸고, 종목의 다른 저널 leg 가 모두 종결이며, 주문일 이후 거부되지 않은 매도가 이 주문 하나뿐이다. 송신 전 기록과 원장 `holdings_baseline_qty` 가 둘 다 있으면 같아야 한다(`holdings_before_send_disagree`). 보유 0 이고 기준 보유(송신 전 기록, 없으면 저널이 증명한 포지션)가 주문 수량과 같으면 `FILLED`(지정가, `balance_inference`, 저널 `filled`; 원장 `holdings_baseline_qty` 가 있으면 그것도 주문 수량과 같아야 한다). `EXPIRED` 에는 **송신 전 보유**(leg 의 기록, 없으면 주문 서비스가 POST 전에 읽어 원장에 남긴 `holdings_baseline_qty`)가 필요하다 — 증명 포지션만으로는 '변화 없음'을 알 수 없다(실행기가 모르는 주식이 판 주식을 대신할 수 있다). 보유가 저널이 증명한 포지션과 같고 주문 수량 이상이며, 그 종목의 모의 주문(전 기간)이 모두 이 실행기의 종결 leg 이고, 송신 전 보유와도 같으며, 직전 세션 주문이면 매도 수량 열이 0 이고, 그보다 오래된 주문이면(매도 수량 열이 없다) 주문일 이후(당일 포함) 체결이 있는 저널 매수가 그 매도 자신의 episode entry 말고는 없을 때만(`a_later_buy_could_hide_the_fill`: 뒤의 매수가 판 주식을 채우면 보유가 그대로다) `EXPIRED` 체결 0(`prior_day_day_order_inference`, 저널 `canceled`). 그 밖(부분 감소, 보유가 증명 포지션·송신 전 보유와 다름, 송신 전 보유 없음, 다른 주문, 불완전·실패 잔고, 원장 행 없음)은 거부하고 사유와 읽은 값을 출력하며 leg 는 그대로 둔다. 모든 leg 를 읽고 판정한 뒤에 쓴다: 읽기가 중단되면 아무것도 쓰지 않고, 쓰기 실패는 그 leg 의 `write_error` 로 보고한다. 한계: auto_trader 밖(HTS 등)의 주문과 모의 원장에 없는 옛 보유분은 어떤 읽기에도 보이지 않는다.
- **손절 지정가는 송신 직전 호가로 정한다 (hk 9179)**: kis_mock 의 손절 leg(첫 송신과 재개 모두)는 송신 전 잔고 읽기 **뒤에** 호가를 다시 읽고, 저널 지정가와 그 매수호가(틱 내림) 중 **낮은** 값으로 보낸다. 잔고 읽기는 호가의 5초를 넘길 수 있고, 재개하는 leg 의 저장 지정가는 더 오래됐다(호가가 내려갔는데 옛 지정가를 걸면 손절이 체결되지 않는다). 값이 바뀌면 claim 메타 `limit_price` 로 함께 커밋한다. 신선한 호가가 없으면 보내지 않고 leg 는 `planned` 로 남는다(`stop_waiting_for_fresh_quote`). 이미 보낸 손절은 다시 가격을 매기지 않는다. 다른 venue 와 entry·target leg 는 바뀌지 않았다.
- **흔적 없는 오래된 매수 leg 의 종결 (hk 8682)**: **매수 leg 만** 종결한다. 주문일(주문번호 없는 leg 는 송신 claim 시각 `claimed_at`/`entry_claimed_at`, 과거 행은 `recorded_at`)이 **2 XKRX 세션 이상** 지났고, 완전한 일별 이력에 이 주문의 행이 없고(주문번호 없는 leg 는 그 종목·방향의 다른 주인 없는 행도 없어야 한다), 완전한 잔고에 **그 종목이 아예 없고**(증명된 다른 leg 의 포지션도 0), 그 주문일 이후 그 종목의 매도가 없으면(원장 행·신호 행·저널 leg; 체결 0 으로 종결된 저널 매도만 예외) `stale_no_evidence`(`broker_status="STALE_NO_EVIDENCE"`, 0 체결, 저널 `canceled`)로 종결하고 로그와 실행 보고(`stale_closed`)에 남긴다. 체결된 매수는 나중 매도 없이는 사라지지 않으므로 이 조건이 0 체결을 증명한다. 그 밖(보유 있음, 매도 있음, 읽기 실패, 개장 전·휴장일)은 미확정으로 남는다. 종결한 leg 는 다시 보내지 않는다. 🔴 **매도 leg 는 이 규칙으로 종결하지 않는다**: 공유 모의 계좌에서 다른 전략의 주식이 실행기가 판 주식을 대신할 수 있고(보유가 그대로여도 체결됐을 수 있다), 송신 전 잔고 기록이 없는 leg 는 구별할 수 없다(기록이 있는 leg 는 위 hk 9179 규칙, 옛 leg 정리는 위 레버). 한계: auto_trader 밖(HTS 등)의 수동 주문은 어떤 읽기에도 보이지 않는다.
- **일별 읽기 사유 기록 (hk 8682)**: 증거에 쓴 일별 이력 읽기마다 `{msg_cd, rows, complete, reason}` 를 leg 메타 `daily_reads` 목록에 남긴다. 서로 다른 기록은 처음 나온 순서로 모두 보존하고 덮어쓰지 않는다(같은 기록의 반복은 더하지 않는다). `reason` 은 닫힌 목록 `no_rows|no_matching_row|matched|identity_mismatch|ambiguous_rows|read_failed` 이며 원문 payload 는 저장하지 않는다. 이 기록은 감사용이다: 저널 쓰기가 실패해도 주문·체결 결과 저장과 leg 상태는 바뀌지 않고 실행 보고 `errors` 에 `stage=daily_read_record` 로 남는다. 삼킨 읽기 실패는 경고 로그와 `stage=daily_read` 로, 증거를 찾지 못한 채 남은 `sending`/`uncertain` 매도 leg 는 `KisMockOrderNotFound` 로 보고한다.
- **취소 반복 금지 (hk 8684)**: 전일 KIS 모의 주문에는 취소를 보내지 않는다. 같은 날 주문의 취소는 leg당 KST 하루 한 번이다. 취소 서비스가 성공으로 답한 **뒤에** `cancel_sent="<KST 날짜>:<증명된 체결 수량>"`을 저널하고, 날짜와 체결 수량이 같으면 다음 회차에서 다시 보내지 않는다(체결 수량이 바뀌면 다시 보낼 수 있다). 서비스가 거부한 취소는 `cancel_failed="<날짜>:<체결 수량>:<n>"`으로 세어 하루 3번까지만 다시 보낸다. 전송 전 예외(게이트·전송 오류)는 마커를 남기지 않아 하루치 취소를 쓰지 않는다. 손절 때문에 나가는 취소(`reason=stop`)는 어떤 경우에도 억제하지 않는다(손절 매도가 그 취소를 기다린다). 증거 조회는 그대로 계속한다.
- **KIS DAY 목표 재설정**: 종결된 목표 행의 체결은 보유 수량에서 빼고, 남은 증명 수량만 **새 목표 leg**(`seq` 증가, 새 client id)로 다시 낸다.
- **취소**: 원장의 주문번호로 기존 kis_mock 취소 서비스(`cancel_order_impl(order_id=…, market="kr", is_mock=True)`)를 부른다. 취소 뒤 증거 조회가 종결을 결정한다. 저널에 주문번호가 없는 leg(미전송)는 취소하지 않는다.
- **비교 arm**: `--arm` 기본값 `both`로 Alpaca paper와 같은 방식(같은 배치의 저장 채점 실행, `full_score`는 저장 순위, `price_only`는 저장 가중치 백분위)을 쓴다. arm별 client id와 journal `strategy_id`가 `level_plan.<rule_version>.<arm>`으로 갈린다. 계좌 잠금 하나를 공유한다.
- **범위 밖**: 실계좌·NXT/SOR 주문, `kr_nxt`·`us`·`us_day`·`upbit`·`binance` 시장, 코어 규칙 변경, 스케줄러 등록, 실현 손익 기록, kis_mock 모의 팬아웃(hk 7314).
- **시세 읽기의 live 경계(중복 경로)**: 주문 검증의 매수 호가 상한 검사(`_fresh_best_ask_for_buy`)도 계좌 모드에 맞는 호스트를 쓴다(`KISClient(is_mock=is_mock)`) — 공용 주문 서비스의 현재가 참고 조회(`_get_current_price_for_order`)는 live KIS 읽기 경로를 사용할 수 있으며 실패 시 지정가를 사용한다. 주문 및 실행기의 KRX 호가는 모의 경로를 쓴다.
- **테스트**: `tests/services/level_plan_mock_executor/`(`test_kis_adapter.py` 호가·세션·KRX 전용 읽기·게이트·원장 증거·중복 하한·POST 훅 호가 나이, `test_kis_runner.py` 가짜 KRX 호가·모의 원장 위의 실행기: 정규장 진입, 세션 밖·오래된 호가 무주문, 귀속 거부, 증명된 체결 뒤 목표, 손절 래치, 만기·대체 취소, uncertain 무재송신, 두 arm · `test_kis_sell_balance.py` 매도 전 잔고 기록·기록 기반 증거·정리 레버 · `test_kis_cli.py` CLI 배선·게이트·루프 창), `tests/scripts/test_dagu_level_plan_mock_kr_dag.py`, `tests/test_hk8411_kis_mock_venue_migration.py`.

### ROB-1474 crypto paper 수동 에피소드

`app/services/mock_strategy/crypto_*`와 `scripts.mock_strategy`의 crypto venue
분기. Binance USDT spot delisted-complete 패널에서 고정
`relative_volatility_20` top-10 long/short, 기본 3일·이름당 1,000 USDT다.
Universe exclusion은 `research.crypto_universe.exclusions` 단일 정의를
producer와 signal builder가 공유한다: 정적 stable list와 Binance USD-peg
종가 규칙(최근 cutoff 이전 완료 일봉 30개가 모두 0.98–1.02 USDT), 그리고
명시 wrapped duplicate(WBTC/BETH/WBETH). 부족하거나 빠진 세션은 peg 증거가
아니며 정적 판정을 유지한다. PAXG는 real-asset token으로 유지한다. producer
manifest와 signal provenance는 `stable_list`, `stable_peg_rule`,
`wrapped_duplicate` 사유를 심볼별 기록한다. 근거 링크와 세부 정책은
`docs/runbooks/rob1474-mock-data-refresh.md` 및
`docs/runbooks/rob1474-crypto-paper.md`를 따른다. 과거 날짜 membership은
재작성하지 않는다.
공통 US PR의 `review.mock_strategy_orders`와 recorder만 쓴다.
주문 전송은 커밋된 one-send claim 뒤에서만, 재전송 불명은 uncertain으로 남는다.
일자별 배치 membership·입력 해시를 고정하고 partial close는 자기 체결 잔량만
새 leg로 닫는다. dust는 열린 잔량이며 gross 실현 P&L은 청산 수량만이다.
read-only preflight는 claim 전이며 전송 직전에도 반복한다. POST 전용 호출
이전의 typed refusal만 no-order 증거로 rejected에 기록할 수 있다. generic
전송/증거 오류는 uncertain 또는 unresolved로 남고 키를 재사용하지 않는다. 진입 주문의 HTTP 4xx 중 401·403·418·429를 제외한 응답만 해당 행을 uncertain으로 남기고 배치를 계속한다. 401·403·418·429, 500 이상, 응답 또는 상태 부재 및 전송·시간 초과 등 기타 오류는 배치를 중단한다.
due 에피소드별 증거 실패는 다른 청산을 막지 않고, 프로세스 취소는 그대로
전파한다. 최초 opened_at은 refresh로 덮어쓰지 않는다.
`MOCK_STRATEGY_ENABLED`와 기존 venue gate·confirm은 기본 off/명시 조건이다.
기존 demo host·예상 credential fingerprint, Alpaca clean 예상 계정 검증을 유지한다.
선물은 배치 확정 후 해당 short 심볼이 isolated·1x가 아니면 one-way·BOTH, 포지션 없음과 미체결 없음을 확인하고 isolated 다음 1x로 설정할 수 있다. 기존 게이트·confirm을 유지하며 dry run은 변경하지 않는다. 변경 시도와 읽기 결과는 entry meta에 기록하고, 재조회 실패는 주문 전 거부다. position mode는 바꾸지 않는다. 선물 isolated·1x·one-way 읽기 검증, cover reduceOnly 필수. 사이징 상한은
운영자 2026-11-02 결정의 이 경로만 제거하며 venue filter와 다른 전략 상수는
유지한다. 스케줄 등록·실거래·배포 없음. 런북:
`docs/runbooks/rob1474-crypto-paper.md`.

### Binance Spot Demo 읽기 전용 스트림 수집기 (hk 6067, 6033 K4)

운영자 결정 D-1(2026-11-22, `dr-6054-1`): `demo-stream.binance.com`·`demo-ws-api.binance.com`을 **데모 전용·읽기 전용·기본 off** allowlist로 허용한다. 설계 `docs/design/6033-mock-venue-streams.md`(K4·D-1·P5–P7). 🔴 주문·취소·원장·REST 서명 경로는 없다.

- **표면**: `app/services/brokers/binance/spot_demo_streams/`(`host_allowlist`·`parsing`·`collector`) + 수동 CLI `scripts/binance_spot_demo_streams.py`. 스케줄러·systemd 등록 없음. `spot_demo` 패키지(서명 REST)는 import 하지 않으며 정적 가드 `tests/services/brokers/binance/spot_demo_streams/test_static_guard.py`가 import 폐쇄(주문·실행·원장·`app.models`·REST transport 없음)와 WS `send` 호출 지점이 구독 요청 1곳뿐임을 고정한다.
- **게이트·심볼**: `BINANCE_SPOT_DEMO_STREAMS_ENABLED` 정확히 "true"(기본 off)일 때만 설정이 만들어진다. `--symbols` 또는 `BINANCE_SPOT_DEMO_STREAMS_SYMBOLS`가 있으면 자동 출처보다 우선한다(최대 60개, 대문자 영숫자이며 초과는 명시적으로 거부). 둘 다 없으면 최신 Binance 레벨 플랜 배치의 `active`·`watch` 행과 `operator_watchlist_current`의 `binance` 종목을 읽고, 합집합이 비면 고정 네 종목을 쓴다. 매 5분 새 집합을 읽으며 심볼 집합이 바뀔 때만 시세 결합 스트림을 한 번 재연결한다. 읽기 실패나 60개 초과는 현재 스트림을 그대로 유지하고 경고한다. 호스트·URL 덮어쓰기 env/CLI 인자는 없다. 사용자 스트림 자격증명은 기존 `BINANCE_SPOT_DEMO_API_{KEY,SECRET}`(없으면 `BINANCE_DEMO_API_*`) 해석기를 그대로 쓰고 값은 로그·출력에 남기지 않는다. `--no-user-stream`은 자격증명 없이 시세만 받는다.
- **호스트 allowlist**: 새 상수 `SPOT_DEMO_STREAM_HOSTS`(위 두 호스트)는 `SPOT_DEMO_HOSTS`(REST)·`PUBLIC_HOSTS`·`PUBLIC_FUTURES_STREAM_HOSTS`와 서로소이고 `PUBLIC_HOSTS`·`SPOT_DEMO_HOSTS`는 넓히지 않았다. 검사는 URL 문자열에서 소켓을 열기 **전**에(설정 생성 시 + 매 dial 시) 수행한다: 정확한 호스트(접미사 불가)·`wss`·포트 443/9443·종류별 경로(`/ws`·`/stream` / `/ws-api/v3`)·userinfo/fragment 거부, mainnet·testnet·futures·REST 호스트는 `DENIED_STREAM_HOSTS` 로 명시 거부. 연결 후 요청 Host/경로가 요청과 다르면(`websockets` 15의 자동 리다이렉트) 닫고 `BinanceLiveHostBlocked`, 프록시는 끈다(`proxy=None`).
- **구독**: 시세 `<sym>@depth20`·`@bookTicker`·`@aggTrade`(결합 스트림 `/stream`), 사용자 스트림은 demo-ws-api의 `userDataStream.subscribe.signature`(HMAC, params `apiKey`·`recvWindow`·`timestamp`·`signature`, 정렬된 params 의 HMAC-SHA256). 🔴 `[unverified]`: 문서상 `userDataStream.subscribe`는 Ed25519 `session.logon`이 필요하고 `.signature`가 HMAC 키를 받는지·데모에서 동작하는지는 P7 스모크로 확인한다. 거절(`status != 200`)은 status·code만 기록하고 시세 스트림은 계속된다. 구독 응답 외에 서버로 보내는 프레임은 없다(ping 응답은 라이브러리).
- **출력**: Redis **스트림**(XADD, 근사 MAXLEN 기본 1000, KIS `book:kis:<symbol>` 선례와 같은 모양) `book:binance_spot_demo:<SYM>`(필드 `ts_received_ms`·`kind`(depth/bookticker/trade)·`json`)과 `fills:binance_spot_demo`(kind `execution_report`/`account_position`/`balance_update`, 그 밖의 사용자 이벤트는 계수만). 값은 정확한 10진 문자열이다. 선택 JSONL(`--record-dir`, UTC 일별 append-only, 수신 원 프레임)은 구독 요청·서명을 기록하지 않는다. malformed 프레임은 버리고 계수하며 Redis 오류는 스트림을 멈추지 않는다(fail-soft).
- 🔴 **체결 스트림은 어떤 원장에도 쓰지 않는다**: `execution_ledger`·`binance_demo_order_ledger` 등 쓰기 없음, 체결 증거로 쓰지 않는다(대조용 관측, V8/P7 몫). 재연결은 지수 백오프(최대 30초)이고 호스트 위반은 재시도하지 않는다. `serverShutdown` 수신 시 재연결한다.
- **테스트**: `tests/services/brokers/binance/spot_demo_streams/`(문서 형태 fixture·호스트 allowlist·파서·collector·게이트 off·정적 가드). 런북 `docs/runbooks/binance-spot-demo-streams.md`. 실연결 스모크(P5–P7)는 병합 뒤 설계 세션이 모의 전용으로 수행한다.

### Binance USD-M 공개 시세 WS 대 REST shadow (hk 7403)

수동·기록 전용 Python collector `app/services/brokers/binance/usdm_quote_shadow/`와 CLI `scripts/binance_usdm_quote_compare.py`는 P4/TREND의 UTC 4h 봉 마감 시각 또는 `--once` 요청에서 BTCUSDT·ETHUSDT·SOLUSDT·XRPUSDT별 비교 행을 append-only JSONL로 남긴다. 운용 스케줄러 등록이나 P4 실행기 wiring은 없다. `--duration`은 다음 4h 봉 마감마다 기록한다. gate `BINANCE_USDM_QUOTE_COMPARE_ENABLED`는 정확히 `true`여야 한다.

- **데이터·출처**: USDⓈ-M 라우팅 규칙에 따라 `fstream.binance.com/public/stream`의 `@bookTicker`와 `fstream.binance.com/market/stream`의 `@aggTrade`, `https://fapi.binance.com/fapi/v1/ticker/bookTicker?symbol=...`의 공개 응답만 읽는다([stream routing](https://developers.binance.me/en/docs/products/derivatives-trading-usds-futures/websocket-market-streams/Important-WebSocket-Change-Notice), [USDⓈ-M REST market data](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/market-data/rest-api)). 행은 WS bid/ask·이벤트/수신 시각·최근 aggTrade, REST bid/ask·요청/응답 시각, 양쪽 spread, mid 차이 bp, WS staleness, 직전 행 이후 재연결 공백(ms)을 담는다. 가격과 파생 decimal은 정확한 decimal 문자열이고 결측·오류는 `null` 및 예외 클래스 코드로 남긴다. 기본 기록 위치는 `data/records/binance_usdm_quote_compare/`이며 UTC 날짜별 JSONL이다.
- **네트워크 경계**: `USDM_PUBLIC_QUOTE_STREAM_HOSTS`와 `USDM_PUBLIC_QUOTE_REST_HOSTS`는 읽기 전용의 좁은 상수이며 `PUBLIC_HOSTS`, Spot/Futures Demo 서명 host allowlist와 분리된다. WS는 category별 정확한 `wss` host/path/channel 조합만 dial 전에 검사하고, 연결 request의 host/path도 확인해 redirect를 거부하며 `proxy=None`을 쓴다. REST는 정확한 `https://fapi.binance.com/fapi/v1/ticker/bookTicker`만, unsigned GET·redirect off·환경 proxy off로 사용한다. signed client·order·user stream·ledger import와 호출은 없다. live public quotes는 참고값이며 demo quote나 demo fill 증거로 쓰지 않는다.
- **보존·검증**: JSONL append 외 DB migration·레저 쓰기는 없다. 실패는 해당 시세를 null로 기록하고 collector를 계속하는 fail-soft다. tests `tests/services/brokers/binance/usdm_quote_shadow/`는 문서 URL을 붙인 fixture·호스트/파서/비교·gate·static boundary를 고정한다. 같은 비교가 실제로 의사결정을 바꿀 만큼 유의미한 차이를 보인 뒤에만 후속 단계로 Go(fillwire) 버전을 검토한다.
- **Dagu**: `deploy/dagu/at-binance-usdm-quote-compare/`는 미등록 복사본이다. 코드나 이 PR은 스케줄러에 등록하지 않는다.

### Binance Demo 라이브 실행 루프 — 전략 플러그형 (ROB-993)

실시간 1m→4h bar 집계(H1 오프라인 builder `research/nautilus_scalping/rob974_features.py`의
`build_complete_4h`를 그대로 재사용 — UTC 경계·결측=NO_SIGNAL·forward-fill 금지 동일 시맨틱) +
플러그형 전략 인터페이스(`evaluate(bars_4h_multi_symbol) -> Signal|None`) + kill switch +
`BinanceFuturesDemoExecutionClient`(ROB-298) 배선. 전략 무관 인프라 — S3 신호엔진 어댑터(ROB-980)는
별도 커밋(미포함), 기본 플러그인 `NullStrategy`는 항상 `None`.

- **패키지**: `app/services/brokers/binance/demo_strategy_loop/` — `bars.py`(H1 재사용 + 1m fetch),
  `strategy.py`(`Signal`/`StrategyPlugin`/`NullStrategy`), `kill_switch.py`(최대동시포지션1 +
  연속 SL/UTC일), `sizing.py`, `execution.py`(open MARKET + reduceOnly close round-trip, ROB-298
  smoke CLI와 동일 lifecycle), `correlation.py`, `orchestrator.py`(`run_tick`)
- **CLI**: `scripts/binance_demo_strategy_loop.py` (default-disabled, `--once`/`--loop`/
  `--paper-signal`/`--readiness`) — `--paper-signal`이 ROB-993 e2e 스모크 경로(주문 1건 데모 왕복)
- **env**: `BINANCE_DEMO_STRATEGY_LOOP_ENABLED`(기본 false) — 기존 `BINANCE_FUTURES_DEMO_*`
  자격증명/호스트 allowlist 그대로 상속, 신규 자격증명 표면 없음
- **kill switch**: env 게이트 + 동시 포지션 1 상한(`count_open_lifecycles` 재사용) + 연속 SL 2회/UTC일
  정지(자체 `strategy_loop_tag`로 스코프, closed root의 `extra_metadata.exit_reason` 워크)
- **하드 인바리언트(R2/R3 적대검증 경화)**: leg notional `[6,10]` USDT·동시포지션 1·연속SL 2는 CLI로
  덮어쓸 수 없는 상수(`sizing.LEG_NOTIONAL_CAP_*`/`kill_switch.LOCKED_LIMITS`), `run_tick`이 네트워크/DB
  전에 자체 검증 — **R3**: cap 입력값뿐 아니라 LOT_SIZE floor 이후 **실현 notional**도 재검증(캡 안이어도
  floor로 $6 밑으로 내려갈 수 있음, 키우지 않고 `sizing_blocked`). `execute_signal_round_trip`은
  reservation 직후 broker-flat pre-submit gate(공유 Demo 계정) + 자기 fill delta 귀속 close 수량 +
  submit/poll 응답 전부 symbol/side/qty/reduceOnly echo 검증(`BrokerEchoMismatch`) + open root를
  reconcile 전부 통과 전까지 `filled`(blocking) 유지(조기 `closed` 전이 금지) 적용 — **R3**: flat gate가
  신호 symbol 하나가 아니라 **계정 전체**(`BinanceFuturesDemoExecutionClient.get_all_positions`/
  `get_all_open_orders`, symbol 파라미터 생략 시 전종목 반환 — 신규 추가)를 보고, reservation 직후 +
  order-test 이후 submit 직전 **두 번** 재확인(완전한 TOCTOU 제거는 아님, 런북 §5). multi-symbol
  decision bucket도 전종목 동일 `close_ts` 아니면 전략 미호출. 상세=런북 §8(R2)·§9(R3)
- **학습루프 척추**: `correlation_id`(`binance-demo-strategy-loop:<tag>:<hash>`) → ledger → `forecast_save`
- **런북**: `docs/runbooks/binance-demo-strategy-loop.md` (§5 — 공유 Demo 계정 간섭 주의: 프로덕션
  demo-scalping 봇과 동일 자격증명 공유 시 계정단 상태 충돌 가능)
- **스케줄러 등록 없음** — CLI 수동 가동만, `--loop`도 operator 소유 foreground 프로세스
- **틱 사유 투영·알림 (hk 6785)**: `TickOutcome.symbol_decisions`는 심볼·결정 시각별 닫힌 사유를 출력한다 — `signal_none`(완전한 입력, 진입 신호 없음), `data_missing_bars`(현재 완료 4h bucket 누락, `missing_buckets`에 epoch ms), `data_fetch_failed`(이력 조회 예외 클래스), `signal_entry`(신호 있음). 어느 데이터 사유도 주문을 만들지 않고 기존 complete-only 집계·공통 bucket 검증을 유지한다. CLI JSON은 이 투영을 `symbol_decisions`로 낸다. foreground `--loop`는 TREND와 같은 Discord ops episode 알림을 공유하며 심볼별 데이터 실패가 2 tick 연속일 때만 발화하고, 기존 `BINANCE_TREND_ALERT_ENABLED` gate·6시간 reminder를 따른다. 이 레인에는 no-signal 영속 관측 행이 없으므로 테이블·마이그레이션은 추가하지 않는다.

### H5-LS-ENV-v1 Futures Demo 수동 어댑터 (847) — 은퇴 (hk 6457, hk 8717 정리)

운영자 결정 `decision/2026-11-25/at-ncp-retire-unused`에 따라 H5 러너 코드(`app/services/brokers/binance/h5/`, `scripts/binance_h5_*`, `app/models/binance_h5.py`, H5 전용 런북과 테스트)를 제거했다. hk 8717의 전체 DB 인벤토리에서 `review.binance_h5_{signals,intents,lane_state,opportunities,nav_samples}`에 활성 writer/reader가 없음을 확인했고, 운영자 지시에 따라 적용 전에 표와 데이터를 `pg_dump`로 보존한 뒤 마이그레이션 `20261214_hk8717_table_cleanup`에서 삭제한다. 적용 전 확인에서 H5 보유 포지션이 0이어야 하며, 마이그레이션도 `entry_reserved`·`holding`·`uncertain` 신호와 `reserved`·`sending`·`acknowledged`·`evidenced`·`uncertain` intent가 있으면 거부한다. 해당 과거 생성 마이그레이션 `20260928_task847_h5_state`는 Alembic 이력으로 유지한다. downgrade는 이전 리비전과 같은 빈 H5 표·색인·권한만 재생성하며 데이터 행은 복구하지 않는다. 기존 데이터 복원은 사전 덤프에서만 수행한다. 같은 PR 의 TREND-TSMOM·ROB-993 공유 코드(`research/nautilus_scalping/rob974_features`, 데모 원장 서비스, 알림 패턴)는 유지했다.

### TREND-TSMOM-v1 Futures Demo 추세추종 패키지 — 상태 코어·실행기·CLI (hk 4702 CT-3, hk 4719 CT-4, hk 4753 CT-5a)

H5와 같은 형태의 별도 어댑터(`app/services/brokers/binance/trend/`)다. 설계 `docs/design/3796-crypto-trend-demo.md` §3.2·§4, 운영자 답 `decision/2026-11-15/at-3796-3797-design-answers`. CT-3(hk 4702)은 상태·상수 코어, CT-4(hk 4719)는 `TrendStrategy`와 **전송 경로가 있는 executor**다(아래 "실행기" 항목). 부분 체결 진입의 managed holding은 hk 4752가 **직렬화** 모델로 완성했다(아래 "부분 체결 진입 관리"). CT-5a(hk 4753)는 수동 CLI·알림·heartbeat·truth gate다(아래 "CLI·kill switch·알림 (CT-5a)"). manifest seal·registry 전이는 CT-5b이며 아직 없다. 운영 스크립트 외부에서는 이 패키지를 import 하지 않는다. P4 라이브 CLI는 순수 전략·사이징·상수만 공유한다(`tests/services/brokers/binance/trend/test_static_boundary.py`).

- **identity·상수**: `IDENTITY = "TREND-TSMOM-v1"`. `constants.LOCKED_LIMITS`가 유니버스 `{BTCUSDT, ETHUSDT, SOLUSDT, XRPUSDT}`, leg notional 상한 60 USDT, 동시 포지션 4, gross 240 USDT, UTC일당 연속 hard-stop 2, UTC주당 conflict 3, 요구 레버리지 1x를 정한다(ROB-993 `LOCKED_LIMITS` 관용구). CLI·env·설정으로 바꾸는 경로가 없고 `assert_limits_locked`가 서비스 생성 시점에 DB·네트워크 이전에 거부한다. 레버리지·margin mode는 readback으로 요구만 하며 이 패키지는 설정을 바꾸지 않는다. ROB-993/H5/ROB-1474의 상수·allowlist·게이트는 건드리지 않는다.
- **상태 테이블**: `review.binance_trend_signals`·`review.binance_trend_intents`(마이그레이션 `20261114_hk4702_trend_state`, 추가형, 모델 `app/models/binance_trend.py`). correlation id는 `binance-trend:<sha256 24hex>`(`keys.py`). conflict 기록은 신호 상태 `conflict_blocked`(자체 사전 차단)·`conflict_rejected`(브로커 거부)와 `conflict_at`·`conflict_detail`(<=200자)에 심볼과 시각으로 남는다.
- **유일한 writer**: `state.TrendStateService`. 쓰기마다 자기 트랜잭션이고 하나의 advisory lock 아래서 직렬화된다. `reserve_entry`는 순수 판정 `entry_gate.decide_entry`로 동시 포지션 4·심볼당 1·gross 240·leg 상한·UTC일 연속 hard-stop 2·conflict 3·`uncertain` 의도가 있는 심볼 차단을 한 번에 판정하고 모든 사유를 돌려준다. `reserve_intent`는 `qty × reference_price`가 그 신호에 예약된 notional 안일 때만 의도를 만들고(전송 시점의 신선한 가격 재검사는 CT-4), `mark_sending`(send fence)은 같은 lock 아래서 자기 예약을 뺀 장부로 모든 진입 규칙을 다시 판정한 뒤에만 `sending`으로 옮긴다.
- 🔴 **두 kill switch는 래치다**: 일일 hard-stop은 당일 청산을 시간순으로 훑어 연속 2회가 한 번이라도 있었으면 UTC일이 바뀔 때까지 멈춘다(다른 포지션의 이후 청산으로 풀리지 않는다). conflict 정지는 해소되지 않은 conflict 기록이 어느 UTC주에든 3건 모이면 걸리고 주 경계로 풀리지 않는다 — 운영자가 `resolve_conflicts`로 기록을 해소(한 번만, 식별자 필수)해야 풀린다(설계 §4.5). 해소는 종결 행의 유일하게 허용된 변경이며 DB 트리거가 그 외 모든 변경을 거부한다.
- 🔴 **uncertain은 재전송하지 않는다**: 서비스는 의도를 `reserved`→`sending`(send fence) 한 방향으로만 옮기고, 전송 불명은 `uncertain`으로 보존한다. `uncertain`을 해소하려면 broker order/client id의 주문 증거와 완전한 position 읽기가 필요하며 그 경로는 `TrendStateService.apply_order_evidence`(CT-4)뿐이다. DB 트리거도 `uncertain`→`reserved`/`sending`/`acknowledged`를 거부한다.
- **DB 가드(어떤 역할이든)**: 두 테이블 DELETE·TRUNCATE 거부, 신호는 `observed`로만 INSERT·식별 열 불변·종결 상태 동결, 의도는 미전송 `reserved`로만 INSERT·요청 열 불변·상태 전진만 허용. downgrade는 행이 하나라도 있으면 거부한다. `at_app`에는 조건부 GRANT(역할이 없을 수 있음)로 SELECT·INSERT·UPDATE만 주고 DELETE는 주지 않는다(하드룰 18). 이 트리거·거부를 완화하지 마라.
- **범위 밖(CT-5b)**: manifest·registry seal 전이와 스케줄러 등록. L(룩백)·hard stop 비율은 CT-5a가 `constants.SEAL_*`(60·0.10)로 고정했고 CT-5b가 그 블록을 참조한다. 어떤 게이트도 열지 않는다.
- **실행기 (hk 4719, CT-4)**: `strategy.py`(`TrendStrategy(StrategyPlugin)`), `sizing.py`·`exits.py`·`exposure.py`(순수), `history.py`(ROB-993 complete-only 1m→4h 수집기), `executor.py`(**패키지에서 브로커에 닿는 유일한 모듈** — 선물 데모 실행 클라이언트 import·`submit_order` 이름·`os.environ` 읽기는 정적 테스트가 이 파일에만 허용한다). 기본 off, 스케줄러 연결 없음.
  - **신호·크기**: 완성 4h bar 종가 `close_t/close_{t-L일}-1`의 부호(결측 bar = NO_SIGNAL, forward-fill 금지). `L ∈ {20,60,120}`와 hard stop 비율(0<f<1, Decimal)은 `TrendStrategy`의 **기본값 없는 필수 인자**이고 CT-5가 seal 때 값을 정한다. 크기는 `cap × min(1, σ*/σ̂)`(σ*=60%, σ̂=20일 EWMA 일수익률 연환산)이며 cap(60 USDT)을 넘는 확대는 없다. 필요한 bar는 `t-k일`(k=0..20)과 `t-L일`의 4h bucket 22개뿐이라 L=120도 심볼당 22요청이다.
  - **전송 순서**: `BINANCE_TREND_DEMO_ENABLED` AND `BINANCE_FUTURES_DEMO_ENABLED`(둘 다 정확히 `"true"`) AND 호출별 `confirm=True`와 정확한 데모 origin·클라이언트 identity를 네트워크·DB 사용 전에 검사 → `reserve_entry` → **계정 전체 flat/conflict 게이트 #1**(완전한 positions+open orders) → 데모 원장 root(`BinanceDemoLedgerService`만) → `reserve_intent` → **게이트 #2 + 신선한 체결가 재검사(예약 notional 이하)** → `mark_sending`(committed fence, 진입 규칙 재판정) → 주문 정확히 1회 → 클라이언트 주문 ID 기준 bounded poll → position 읽기가 체결을 확인할 때만 `holding`/`closed`. 반응(echo) 불일치·미지 status·전송 예외는 fence 이후 전부 `uncertain`이며 재전송하지 않는다(Binance가 음수 `code`를 담은 4xx로 거절한 경우만 주문 부재 증거로 `rejected`; 408/418/429/5xx/읽기 불가 본문은 증거가 아니다). `uncertain`은 주문 not-found만으로 풀리지 않는다.
  - **틱 소유권·복구**: 한 번에 한 틱만 레인을 소유한다(`TrendStateService.tick_lease`, 틱 전체 동안 잡는 세션 advisory lock, 두 번째 틱은 대기 없이 거부, 전송 fence 직전마다 `lease.check()`로 소유 재확인). lease는 충돌 완화이고 **복구의 안전성은 lease가 아니라 순서에서 나온다**: 미전송 예약 복구(`reserved` 의도, 의도 없는 `entry_reserved` 신호)는 **상태를 먼저 원자적으로 해제(claim)한 뒤** 데모 원장 root를 푼다 — 해제된 의도는 더 fence할 수 없고, 송신자가 먼저 fence했으면 claim이 실패해 아무것도 건드리지 않는다. 원장 해제가 실패하면 `list_released_client_order_ids`(최근 rejected 의도 + blocked/conflict 신호의 진입 root)를 매 틱 훑는 정리 경로가 pre-send 행을 다시 푼다. 이미 보내진(sending 이후) 의도는 복구가 건드리지 않는다.
  - **부분 체결 진입 관리 — 직렬화 (hk 4752)**: `PARTIALLY_FILLED`로 남은 진입 의도는 `acknowledged`로 유지되고 진행(체결 수량·평균가)만 기록하며, **그 노출은 매 틱 관리된다** — hard stop(기록된 체결 평균가, 1m 극값·실패 시 4h 결정·현재 호가), signal flip, time exit을 holding과 같은 규칙으로 판정한다. 🔴 **직렬화**: 진입 주문이 살아 있는 동안 청산을 보내지 않는다(진입 체결과 청산 체결이 브로커 position 하나에 동시에 존재하면 상태가 각 흐름을 position에 독립 대조할 수 없다). 관리 동작은 **잔량 취소**(`TrendDemoClient.cancel_order` — submit과 같은 env 이중 게이트·호출별 `confirm=True`·정확한 데모 origin·trend 클라이언트 id·응답 echo 검증)뿐이고 진입 주문은 절대 재전송하지 않는다. 취소 응답이 불명확해도 주문 상태 재조회가 권한자이며, 상태를 못 읽는 `uncertain` 의도는 직렬화를 증명할 수 없으므로 취소·청산 어느 것도 보내지 않고 그 심볼을 차단한 채 `partial_entry_exposure_open`+`partial_entry_stop_breached`로만 보고한다. 진입이 종결(CANCELED/EXPIRED/FILLED)되면 그 시점의 체결 수량이 `holding`이 되고, 청산은 **브로커가 증명한 잔량 전부**를 lot step으로 내림해 보낸다 — 결정 시점 이후에 들어온 체결도 그 한 번의 청산이 덮는다. 비용 기준은 종결 시점 브로커 누적 평균가이며(청산이 진입보다 먼저 존재할 수 없으므로 청산 조정 기준이 필요 없다), 실현 손익은 (청산가−진입가)×청산수량을 체결마다 누적한다. 🔴 **hard stop은 래치**: `TrendStateService.record_exit_decision`이 결정 시점에 `exit_reason`/`exit_at`을 기록하고(첫 기록 고정 — `_apply_exit`가 덮어쓰지 않는다) 가격이 회복돼도 포지션을 청산한다. 일일 kill switch는 `state='closed'`가 아니라 **`exit_reason='hard_stop'`이고 `exit_at`이 그 UTC일인 신호**를 센다 — 진입이 다음 UTC일에 종결돼도 stop은 발생한 날에 계수되고 UTC일이 바뀌면 풀린다. `partial_entry_exposure_open`은 정보 이벤트로 남는다.
  - **청산 수량 대사**: 청산은 레인 잔량이 브로커 position과 정확히 같을 때만 보낸다(수동 증감 등으로 다르면 fence 전에 거부 — 상태가 사후 position을 대사할 수 없다). 호가 조회 실패는 청산 판단을 막지 않는다(호가는 선택 증거). 시장가 lot 필터의 `minQty`/`maxQty`가 0(문서상 "시장가 제한 없음")이면 `LOT_SIZE` 값, 없으면 한 step(min)으로 대체한다. 진입 노출 시작 시각은 주문 마지막 갱신이 아니라 **예약 시각**(체결보다 늦지 않은 경계)이다. 원장 쓰기가 실패하면 공유 세션을 rollback한 뒤 계속한다.
  - **부분 체결**: 양의 `executedQty`를 가진 종결 주문(CANCELED/EXPIRED 포함)은 그 수량의 체결로 `filled` 생명주기에 기록한다(`partial_terminal_fill` 메타). 되돌릴 수 없는 `anomaly`로 보내지 않는다 — 그러면 root를 닫을 수 없고 슬롯이 영구히 막힌다.
  - **1m 연속성**: hard stop 1m 창은 기대하는 모든 완료 분이 있어야 `minutes_ok`다. 빈 응답·누락 분은 조회 실패와 같이 "4h 결정만" 폴백이다.
  - **충돌**: 신호 심볼에 우리 것이 아닌 position·open order가 있으면 `conflict_blocked`(미전송), 브로커 거절 뒤 같은 증거가 보이면 `conflict_rejected`를 기록하며 둘 다 주 3건 래치로 센다.
  - **청산**: 우선순위 hard stop → signal flip → time exit(30일). 모든 청산은 `reduceOnly` MARKET one-way, 수량은 `min(레인 잔량, 브로커 position)`을 lot step으로 내림한 값이며 브로커가 보유 방향을 보이지 않거나 해당 심볼에 미체결이 있으면 보내지 않는다. hard stop은 4h 마감 사이를 체결 분(分)을 포함한 이후 1m 극값(최대 24시간; 체결 분의 체결 이전 극값은 감시가 더 일찍 걸리는 쪽으로만 작용)과 현재 호가로 감시하고, 1m 조회가 실패한 틱은 **4h 결정(완성 bar 종가)만** 쓴다. `exit_reason`은 `constants.EXIT_REASONS={hard_stop, signal_flip, time_exit}` 하나뿐이며 `TrendStateService`가 모든 쓰기 전에 검증한다(DB CHECK 없음). 청산은 진입 규칙(kill switch·cap)에 막히지 않는다.
  - **금지**: leverage·margin mode 변경, 부분 체결 진입의 잔량을 직렬화 목적으로 취소하는 것 외의 모든 주문 취소(취소는 이 한 경로뿐이고 청산·미해결 의도의 해소 수단이 아니다), smoke order-test(클라이언트가 거부), 기존 ROB-993/H5/ROB-1474 상수·allowlist·게이트 변경, 선물 데모 클라이언트의 호스트 allowlist 변경.
  - **wire 계약 테스트**: `test_wire_contract.py`가 `wire_fixtures.py`의 **원문 JSON 텍스트**(문서 예시 기반, 출처 URL 병기, 실측 캡처 아님)를 실제 `httpx.Response`로 클라이언트 파싱 계층에 통과시킨다(주문 submit/query, positionRisk, positionSide/dual, openOrders, exchangeInfo 필터, bookTicker, klines, 오류 본문). 가짜가 파이썬 타입을 넣어 못 보던 문자열 필드·bool/문자열 혼재·누락 필드를 고정한다. 새 Binance 읽기 필드를 쓰면 픽스처부터 추가한다.
  - **테스트**: `test_executor.py`(가짜 클라이언트·원장·상태, 모든 거부 경로의 전송 0건 단언), `test_client_history.py`, `test_strategy_sizing.py`, `test_exits_exposure.py`, DB 전이는 CI의 `test_state_exec_db.py`.
- **CLI·kill switch·알림 (hk 4753, CT-5a)**: `scripts/binance_trend_demo.py`의 네 모드(`--once`/`--loop`/`--manage-only`/`--readiness`)는 모두 `BINANCE_TREND_DEMO_ENABLED` AND `BINANCE_FUTURES_DEMO_ENABLED`(정확히 `"true"`) AND 호출별 `--confirm-demo`를 네트워크·DB 사용 전에 검사한다. `--readiness`는 게이트·envelope·`constants.SEAL_LOOKBACK_DAYS`(60)·`SEAL_HARD_STOP_FRACTION`(0.10)만 출력하고 HTTP·DB·자격증명을 쓰지 않는다. `--manage-only`는 executor의 `run_tick(manage_only=True)`로 미해소/미전송 intent 정리·uncertain 차단·보유 관리까지만 수행하고 평가 루프 전에 `entries_skipped_manage_only`로 돌아오며 `_enter`도 거부한다(전송 0건, 테스트가 단언). 단독이면 1회 관리 tick이고 `--loop`와 결합하면 매 tick 관리만 한다(은퇴 시 flat 확인까지 반복, 강제 청산이 아니다). `--loop`은 60초 간격 foreground이고 스케줄러·systemd 등록이 없다. pi 배포(`deploy/shiftgate/pi/swap-trend-pair.sh`)만 러너와 감시자를 `-d` 로 띄우며 자동 재시작 정책(`--restart`)은 주지 않는다. 쌍은 계정 truth gate(`scripts.binance_trend_truth_gate`) PASS 뒤에만 교체되고, 호스트가 재부팅되면 다음 배포나 수동 시작 전까지 내려가 있다(운영자 결정 `decision/2026-11-29/at-deploy-grant-and-7185`).
  - 🔴 **kill switch 알림**: 두 래치(연속 hard stop 2/UTC일, gross·동시 포지션 cap)는 `entry_gate`가 그대로 판정하고, conflict 주 3건 래치가 진입을 거부하면(`entry_refused:…conflict_week_limit_reached`) `control.tick_failures`가 `kill_switch_conflict_week` 버킷으로 ERROR 알림을 낸다(설계 §4.4). 다른 `entry_refused`(사이징·cap)는 정상 동작이라 알린다 하지 않는다. conflict 기록 자체(`entry_conflict_blocked`/`entry_conflict_rejected`)도 알림 버킷이다 — 주 3건 래치가 걸리는 순간이 바로 그 기록이므로, 나중의 `conflict_week_limit_reached` 거부만 알리면 래치 발동 시점을 놓친다.
  - **알림**(`trend/alerting.py`): `BINANCE_TREND_ALERT_ENABLED` 정확히 `"true"`일 때만, 기존 ops Discord 웹훅(`settings.discord_webhook_alerts`)으로 `stopped`/`error`/`heartbeat_missed`(+ 테스트)를 보낸다. 계획된 pi 교체(`swap-trend-pair.sh`)가 정지 직전에 쓴 표식(러너 nonce, TTL 120초)과 맞는 SIGTERM 은 `stopped` 를 보내지 않고 로그만 남긴다(hk 9524; 표식이 없거나 맞지 않거나 오래되면 알린다). 에피소드당 1회, 리마인더 최대 6시간 1회, 전송 실패 5분 뒤 재시도, 전송 타임아웃 5초·예외 삼킴. 틱 알림은 백그라운드 태스크라 tick을 늦추지 않고, 알림 경로가 깨져도 tick 결과·exit code가 바뀌지 않는다.
  - **heartbeat**: `--loop`은 세션 advisory lock(`auto_trader:binance_trend_runner`)을 **러너 수명 동안 체크아웃한 단일 `AsyncConnection`**에 잡는다(풀 `AsyncSession`의 commit은 물리 연결을 반납하지만 세션 advisory lock은 그 연결에 남으므로 그 연결을 풀에 돌려주면 안 된다). 🔴 **잠금 소유와 heartbeat는 분리한다**: `open()`은 `acquired`/`held_by_other`/`unavailable` 세 결과를 돌려주고(경쟁 러너와 DB 장애를 구분), `stamp()`는 그 연결에서 benign `SELECT 1`만 실행해 `pg_stat_activity.state_change`를 갱신한다. 일시적 statement 오류는 rollback으로 aborted transaction을 끝낸 뒤 로그만 남기고 loop을 계속하며(다음 tick 재시도, 계속 실패하면 watcher stale 알림), **backend 사망이 증명된 경우에만** False로 loop을 종료한다(그때 잠금도 함께 사라진다). unlock이 실패한 연결은 풀로 돌려주지 않고 invalidate한다. `scripts/binance_trend_heartbeat_watch.py`는 `pg_locks`와 `pg_stat_activity`만 SELECT로 읽고, **이 watcher가 러너를 한 번이라도 본 뒤의** 잠금 부재 또는 10분 초과 touch를 `heartbeat_missed` 1회로 알린다(한 번도 못 본 absent는 사고가 아니고, DB 읽기 실패는 `unreadable`이다). 🔴 이 레인에는 durable tick stamp가 없으므로 **본 뒤의 잠금 부재가 사망 신호**다(운영 순서: 러너 첫 tick 뒤 watcher 시작, 정지 시 watcher 먼저). 러너 **프로세스** 사망(SIGKILL/OOM)을 잡는 경로이고(같은 호스트의 watcher는 호스트 상실을 잡지 못하며 그 구간은 호스트 감시(desk 소관)에 의존한다) 스케줄…
  - **truth gate**(`trend/truth_gate.py` + `scripts/binance_trend_truth_gate.py`): 서명 GET·SELECT만으로 `demo_host_identity`·`one_way_position_mode`·`account_isolated_1x`(유니버스 4종 readback)·`account_flat_vs_trend_state`(미해소 intent 0, `holding` 외 활성 신호 0, foreign 포지션 0, 자기 `holding` 과 position 수량·방향 일치)를 판정하고 exit 0/2로 PASS/FAIL을 낸다. 주문·취소·레버리지·마진·원장 쓰기 도달이 없음을 AST 테스트가 고정한다. 런북 `docs/runbooks/binance-trend-demo.md`의 명령·플래그는 테스트가 실제 argparse와 대조한다.
- **테스트**: `tests/services/brokers/binance/trend/`(순수 판정·상수 잠금·정적 경계·마이그레이션 형태는 로컬 실행, DB 트리거·예약 경쟁·마이그레이션 왕복은 CI의 run-owned test DB). CT-5a: `test_alerting_control.py`(에피소드·kill switch 버킷·heartbeat 정책·잠금), `test_truth_gate.py`(판정·실패 격리·읽기 전용 AST), `test_cli.py`(모드별 게이트 거부·manage-only·알림 non-blocking), `test_executor.py`의 manage-only 단언, `tests/scripts/test_binance_trend_ncp_playbook.py`(런북 플래그 대조).
- **틱 사유·알림 (hk 6785)**: `TrendTickResult.decisions` 및 `scripts/binance_trend_demo.py`의 tick JSON은 심볼별 `signal_none`·`data_missing_bars`(누락된 필수 bucket epoch ms)·`data_fetch_failed`(예외 클래스)·`data_incomplete_minutes`(hard-stop 1m continuity 실패)·`signal_entry`·`signal_exit`를 구분한다. 기존 `review.binance_trend_signals`는 실제 진입 시도만 저장하고 no-signal 행/사유 컬럼이 없으므로 스키마는 바꾸지 않는다. 두 runner의 foreground `--loop` 알림은 심볼별 `data_missing_bars`/`data_fetch_failed`가 2 tick 연속일 때 기존 Discord ops episode 경로로 전달하고, 회복 시 episode를 닫는다. 기존 gate 및 규칙대로 최초 1회 및 최대 6시간 간격 reminder이며 `signal_none`·`data_incomplete_minutes`는 이 알림에 들지 않는다. 결정 투영은 주문·상태 게이트를 바꾸지 않는다.
- **forecast (hk 4760)**: `trend/forecast.py`가 H5와 같은 학습 척추를 잇는다 — forecast id는 `uuid5(correlation_id)`로 결정적이고, 브로커가 증명한 진입 체결(`holding`, 진입 의도 `settled`) 후에만 `review.trade_forecasts`에 저장하며, 실제 held close(`closed`) 후에만 실현 손익에서 추정 테이커 수수료(`fees_usdt`, 체결 증거마다 `executed*avg*TAKER_FEE_RATE` 적립 — H5와 같은 비용 모형)를 뺀 값으로 해소한다. 트렌드 상태 테이블에는 forecast 열이 없으므로 forecast 행 자체가 멱등 기록이다(기존 행=저장 완료, `open` 아님=해소 완료). 저장·해소 실패는 틱 결과·주문·전송 수를 바꾸지 않는 fail-open이며 매 틱 관리 구간의 복구 스캔(`list_forecast_recovery_signals` 후보를 `repair_forecasts`가 세션 하나·SELECT 하나로 일괄 대조)이 놓친 쓰기를 재시도한다.
- **USD-M 수입 증거 (hk 7369)**: `app/services/brokers/binance/usdm_income/`가 Futures Demo 계정의 `GET /fapi/v1/income`을 서명 GET으로 읽어 `FUNDING_FEE`·`COMMISSION`·`REALIZED_PNL`만 `review.binance_usdm_income`에 append-only로 저장한다. 키는 `(income_type, tran_id)`다 — Binance는 `tranId`를 incomeType별로만 유일하게 보장한다. UPDATE·DELETE·TRUNCATE는 트리거가 모든 역할에 거부하고 `at_app`는 테이블 SELECT·INSERT와 시퀀스만 받는다(역할 부재 시 grant 생략). 수집은 수동 `scripts/binance_trend_income.py`뿐이며 dry-run이 기본, `--commit`만 store를 통해 삽입한다 — 스케줄러·주문 경로가 없다. Binance가 2026-10-16에 제거한 `page` 파라미터 대신 `startTime` 전진 + `(incomeType, tranId)` dedupe로 페이지한다. 각 행은 심볼·시각이 `[entered_at, exit_at)` 창에 드는 신호에 귀속되고(겹치면 가장 늦은 `entered_at`), 귀속 불가는 `no_symbol`/`no_window`로 사유를 남긴 채 보존한다 — 미지의 비용을 0으로 만들지 않는다. `entered_at`은 예약 시각·`exit_at`은 청산 결정 시각이므로 창 밖 수입(결정~최종 청산 공백 등)도 `no_window`로 남는다. trend 테이블은 `TrendStateService.list_held_signal_windows`의 SELECT만 소비하고 이 패키지는 그 테이블 이름을 모른다(정적 경계). truth gate 출력의 `income` 블록은 저장 행의 포지션별 funding/commission/realized 합계·미귀속·커버리지 증거이며 verdict·checks를 바꾸지 않는다(읽기 실패는 `{"error": 예외 클래스명}`으로 격리). 저장 행의 `signal_key`/`attribution`은 최초 관측 기록일 뿐 — 리포트·truth gate는 읽을 때마다 현재 proven 창으로 귀속을 재계산하므로 창이 나중에 증명돼도 행을 다시 쓰지 않고 정확히 귀속된다(append-only 유지). 합계는 `(signal_key, asset)`·`(reason, symbol, asset)` 단위로 묶어 다른 denomination을 합산하지 않고, 각 버킷의 `rows_by_type`이 관측된 행 수를 타입별로 남겨 "행 없음"과 "관측된 0"을 구분한다. 커서 밀리초에 꽉 찬 페이지(포화 버킷)는 `limit=1000`으로 한 번 재시도하고 그래도 못 비우면 `truncated`로 보고한다 — 조용한 행 손실 금지. Binance의 ~3개월 수입 보존 한계는 `retention_floor_ms`/`retention_limited`로 보고에 명시한다.

### 자율 주문 Discord 알림 (hk 7004, hk 7008, 6939 N7)

`app/services/autonomous_order_alerts.py` 는 6939 §3 I12 의 알림 표면이다(운영자 결정
`decision/2026-11-27/at-autonomous-strategy-orders` 항목 7). 주문 경로가 **자기 커밋 뒤에**
호출하며, 이 PR 은 emitter·이벤트 어휘·메시지 형태와 그 테스트만 더한다 — 호출자 배선은 N10+ 다.
닫힌 이벤트 여섯: `order_accepted`·`order_refused`·`order_uncertain`(live 주문),
`fill_booked`(체결), `stop_loss_sent`(자동 손절 전송), `kill_freeze`(계좌 킬 동결).

- **게이트**: `AUTONOMOUS_ORDER_ALERTS_ENABLED` 가 정확히 `"true"` 일 때만 동작한다(기본 false,
  그 밖의 값은 전부 off). off 면 태스크를 만들지 않고 아무것도 보내지 않는다.
- **채널**: 기존 ops Discord 웹훅 `settings.discord_webhook_alerts` 하나뿐이다. 미설정이면 전송 없이
  False 를 돌려준다. 새 provider·Telegram 경로·스케줄러 연결은 없다.
- **멱등**: `(kind, event_key)` 쌍당 메시지 하나다(hk 7008). E1 저널 키 하나가 여러 전이를
  덮으므로(`stop_loss_sent` + `order_uncertain`/`accepted`/`refused`, uncertain 뒤 화해된
  결과) kind 가 신원의 일부다. `event_key` 는 **전체 문자열 그대로** 비교한다 — 표시는
  200자로 자르지만 중복 판정은 자르지 않으므로 접두어만 같은 두 키는 합쳐지지 않는다.
  키 자체는 **전이 하나의 신원**이어야 한다: 추가 전용 저널·원장 행은 행 키가 kind 별로
  충분할 수 있지만, 변하는 행(`review.account_control` 의 계좌당 하나인 킬 행)은 키 안에
  전이 식별자(예: 동결 행의 `updated_at` 또는 활성화 순번)를 넣어야 한다 — 재활성화 뒤의
  두 번째 동결은 새 신원이지 억제된 중복이 아니다. 전송 중이거나 이미 전송된 쌍은 버린다.
  멱등성의 근거는 **프로세스 전역 인스턴스**
  (`get_default_alerter()`/`emit_order_alert()`)의 기억이므로 이벤트마다 새 인스턴스를 만들지 마라.
  최근 `MAX_REMEMBERED_KEYS`(2048)개만 기억하며, 그보다 오래된 키의 재시도는 다시 보낼 수 있다.
  `plan_head_id` 는 `review.daily_plan_heads.id` 와 같은 UUID 다(`PlanBinding.plan_head_id`).
- **fail-open**: 전송은 백그라운드 태스크이고 5초 타임아웃·예외 삼킴이다. 호출자의 결과·exit code·
  지연을 바꾸지 않는다. 실패·타임아웃한 키는 풀려서 재시도가 다시 시도할 수 있다 — 모호한
  타임아웃은 한 메시지를 중복시킬 수 있고 그 대가를 택한다(TREND 알림과 같은 선택). 종료 시
  `drain()` 이 상한 안에서 기다린다.
- **메시지**: 한국어 제목과 계좌(마스킹)·종목·구분(매수/매도)·수량·가격·계획(head/seq/row_key)·
  사유 코드·이벤트 키. 계좌 필드는 계좌 모드(`kis_live`·`toss_live`·`upbit_live`·모의 계좌)이고,
  두 자리 이상 연속 숫자가 있으면 계좌번호로 보고 고정 `[MASKED]` 로 바꾼다(접미 노출 없음).
  수량·가격은 정확한 decimal 문자열이다.
- **경계**: 이 모듈은 브로커·주문·원장·DB 모듈을 import 하지 않는다 — 직접 import 정적 테스트
  (`tests/services/test_autonomous_order_alerts.py::test_module_imports_no_broker_order_or_ledger_surface`)와
  **전이 import 폐쇄** 테스트(`::test_import_closure_loads_no_db_modules`, 새 인터프리터의
  `sys.modules` 검사)가 함께 고정한다. Discord 전송은 리프 모듈 `app/core/discord_transport.py`
  를 거친다 — `app.monitoring.trade_notifier.transports` 는 그 함수를 재수출할 뿐이고, 그
  서브모듈을 import 하면 패키지 `__init__` 이 DB 를 읽는 notifier 서비스를 끌어오기 때문이다.
  원장 커밋이 권한자이고 알림은 그 뒤의 다운스트림이다 — 알림 실패는 커밋된 체결·주문 결과를
  되돌리거나 바꾸지 않는다. `accepted` 는 체결이 아니다.
- **테스트**: `tests/services/test_autonomous_order_alerts.py` — 이벤트별 메시지, (kind, 키)
  중복 억제·전이별 키, UUID `plan_head_id`, 웹훅 오류·타임아웃 fail-open, 게이트 off 무전송,
  정적 경계와 import 폐쇄.

### 일일 손실 감시와 DAILY_LOSS_FREEZE (hk 7119, 6939 N5)

설계 6939 §3 I3·I13, 운영자 답 Q2·Q6(`decision/2026-11-28/at-operator-list-recommended`).

- **계좌 kill 행**: `review.execution_account_control`(hk 5441)에 `kis_live_kr`·`kis_live_us`·`toss_live_kr`·`toss_live_us`를 더하고 마이그레이션 `20261128_hk7119_loss_freeze`가 각각 `GLOBAL_FREEZE`로 심는다(I13). 행 부재·판독 실패는 기존 리더대로 freeze다. 새 저장 mode `DAILY_LOSS_FREEZE`는 리더가 `GLOBAL_FREEZE`로 읽고 사유에 원인을 남긴다. 🔴 UPDATE 트리거: account 불변, `system:` writer는 `system:daily_loss_monitor`로 `ACTIVE`→`DAILY_LOSS_FREEZE`만 가능(해제는 운영자 명령 `scripts/execution_mandates.py control` 뿐). DELETE·TRUNCATE 거부는 그대로, at_app은 조건부 SELECT·UPDATE, downgrade는 운영자가 만든 상태(새 계좌 행이 seed와 다름)나 어떤 계좌의 DAILY_LOSS_FREEZE 행이 있으면 거부하고, 아니면 DELETE 트리거를 그 문장에서만 풀어 seed 행만 지운다(hk 7132). cancel 경로는 바뀌지 않는다(Q6). 운영자 명령 `scripts/execution_mandates.py control --account`는 다섯 계좌 모두를 받는다.
- **계산기** `app/services/daily_loss_monitor/rules.py`(순수, Decimal KRW): KST 하루 P&L = 오늘 매도의 FIFO 실현손익(시작 lot은 KST 자정 평가가, 오늘 매수는 원가+수수료+세금, 매도 수수료·세금 차감) + 열린 lot 평가손익. 잠금 상수 `DAILY_LOSS_LIMIT_KRW=500000`(env·CLI·인자로 바꿀 수 없음). 손실 ≥ 한도이거나 어느 부분이든 측정 불가(닫힌 사유: `fee_estimate_unavailable`·`quote_stale`·`quote_unavailable`·`reference_price_unavailable`·`position_oversold`·`fx_unavailable`·`provisional_fill_unreconciled`·`ledger_unreadable`…)면 freeze다(Q2: unknown은 0이 아니다).
- **보수적 기준 (ESC 703542 답)**: ① 브로커가 수수료를 주지 않은 체결(`fee_basis` NULL·`not_provided`)은 정책 `order_proposals.auto_approve.round_trip_cost_bps`(retro와 같은 출처)를 각 체결 금액에 곱하고, KR 매도는 수수료 기록 여부와 무관하게 기록된 세금이 없으면 18bp를 더한다; 기록된 수수료의 통화가 없으면 `fee_currency_unknown` — 손실을 과대평가만 한다. `fee_bases=estimated`와 rate source·정책 version·hash를 출력에 남기고, 정책을 읽지 못하면 `fee_estimate_unavailable`로 freeze. 기록된 수수료는 그대로 쓴다. ② 열린 lot은 거래소 정규장 안에서는 10분 이내 신선한 호가(`fresh_quote`), 밖에서는 직전 완료 세션 공식 종가(`last_session_close`, `strategy_sleeves.marks.latest_close_marks` — 달력상 마지막 완료 세션의 종가가 아니면 None → freeze). crypto는 항상 신선한 호가. ③ USD는 실행 시점 USD/KRW 스냅샷(출처·시각 기록, 유효 기간이 지난 quote는 거부)을 쓴다. 🔴 설계 문구 "fill FX"(체결 시점 환율)와 다르다 — 원장에 체결별 환율이 없기 때문이다.
- **리더** `reader.load_account_fills`: `execution_ledger_in_effect()` AND. 증명할 수 없는 모양은 전부 닫힌 사유다 — 종목별 최신 opening seed(`SEED-*`)가 이전 행을 대체(seed가 당일이면 `seed_within_day`), 한 브로커 주문(`supersede.order_identity`)의 행은 하나의 체결로 접는다(Upbit 체결별 행은 접지 않고 각자의 시각·가격을 유지, 행마다 기록된 수수료의 통화가 맞아야 하고 기록·미기록이 섞이면 unproven, KIS reconciler·Upbit `fill_seq=0` 누적 행은 정확히 하나만, Toss 누적 평균가 행은 previous→cumulative 사슬로 재구성하고 그 기록이 없는 Toss 주문은 한 행일 때만 인정, 아니면 `order_evidence_unproven`), websocket 행은 같은 identity의 authoritative 행이 그 수량 이상을 부킹하고 마지막 websocket 체결 이후에 쓰였을 때만 덮인 것(cutover 이후 날짜 무관, 아니면 `provisional_fill_unreconciled`), 브로커 체결 시각이 아닌 시각 기준 행이 KST 자정 양쪽에 걸칠 수 있으면 `fill_day_unproven`(US는 하루, crypto는 기한 없음), 창이 KST 자정 이전에 시작하고 90분 이내까지 끝나는 최근 90분 내 성공 non-dry-run reconcile 실행(KIS 계좌는 **자기 시장을 덮은** run — `kis_live_kr` 은 kr, `kis_live_us` 는 us; hk 7902)이 없으면 `reconcile_unproven`(Toss는 reconcile run 행이 없어 항상 freeze — 후속 hk 7126). 심볼은 US `to_db_symbol`, crypto `to_upbit_symbol`로 정규화한다. 원장 순수량은 브로커 보유와 종목별로 같아야 하며 아니면 `holdings_unverified`(보유는 CLI 전용 `scripts/daily_loss_holdings.py`의 읽기 전용 view로만 읽는다: KIS `fetch_my_stocks_with_completion`(완주 증거 필수), Toss `holdings`, Upbit `GET /v1/accounts`(엄격 파싱)와 `GET /v1/orders/open`(부분 체결된 미체결 주문이 있으면 freeze — Upbit 대사는 done/cancel 주문만 부킹한다); 실패·부분 읽기는 freeze. 정적 테스트가 CLI import 폐쇄에 주문·취소·정정 모듈이 없고 허용 메서드만 호출함을 고정한다).
- **평가가 (`marks.py`)**: KST 자정 기준가와 현재가를 같은 규칙으로 정한다 — crypto는 항상 10분 이내 1분봉, KR(NXT 08:00–08:50·KRX 정규·15:40–20:00)·US(04:00–20:00 ET, 조기 폐장일 포함) 거래 창 안이면 신선한 1분봉(`fresh_quote`), 그날 창이 끝난 뒤의 틈이면 그 창 끝 10분 이내 봉(`segment_close`; KRX 15:30 단일가 봉과 hk 6757 정정 포함). 거래량 0 봉과 0 이하 가격은 평가가가 아니다, 첫 창 전·휴장일이면 직전 완료 세션 종가(`last_session_close`). US Toss 데이마켓(20:00–04:00 ET)은 창이 아니다.
- **수동 CLI** `scripts/daily_loss_monitor.py`(미리보기 기본, `--commit`만 쓴다). 신선한 호가는 DB 1분봉(research KR/US, `crypto_candles_1m`), 시작가와 장외 평가가는 `latest_close_marks`. 🔴 스케줄러·Dagu 등록 없음. 감시 패키지는 브로커·주문 모듈을 import하지 않는다(정적 테스트 `tests/services/daily_loss_monitor/test_kill_and_boundary.py`).

### Execution Intent Gateway (ROB-1440)

기계식 전략용 주문 경계. Python 이 무엇을(버전·인가·상한이 있는 intent), Go 실행기가 언제·얼마에(그 안에서)를 맡는다. Go 는 브로커·DB 에 직접 닿지 않고 child request 만 보낸다. 🔴 **전송 경로는 ROB-1461 의 loopback HTTP 라우트 하나뿐이다** — `app.main`·MCP·스케줄러 연결 0, 기본 비활성. 게이트웨이를 import 하는 `app/` 모듈은 패키지 밖에서 `app/routers/execution_intent_gateway.py` 와 `app/execution_intent_gateway_server.py` 뿐이다(`test_only_the_loopback_route_wires_the_gateway_to_a_transport`).

- **스키마**: `app/schemas/execution_intent.py` (`ExecutionIntentV1`, submit/amend/cancel child; hk 5441 부터 `ExecutionIntentV2`·`UpbitSubmitChild` — 아래 "upbit_live 계좌")
- **패키지**: `app/services/execution_intent_gateway/` — `decisions`(순수 거부 규칙) · `store`(두 테이블의 유일한 writer) · `gateway`(순서) · `kis_mock_forwarder`(기존 주문 함수 호출, `is_mock=True` 고정)
- **테이블**: `review.execution_intents`(불변, v1 = `kis_mock`/`krx`, v2 = `upbit_live`/`upbit` 를 `schema_version` 별 CHECK 가 결속), `review.execution_child_requests`(write-ahead journal). 마이그레이션 `20261101_rob1440_intent_gw`, `20261120_hk5441_upbit_gw`. at_app 은 DELETE 없음, journal UPDATE 는 결과 컬럼 4개만, intent UPDATE 는 `FOR UPDATE` 잠금용 `id` 하나만. 🔴 트리거가 어떤 역할이든 intent 변경·삭제, journal 요청 필드 변경·삭제, `sending`→`accepted`/`uncertain` 외 전이, 결과를 미리 담은 새 행(초기 상태는 `sending`/`refused`, `broker_order_id`·`result` 는 NULL)을 거부한다. intent 는 CHECK 가 스키마 상한을 반복하고 트리거가 만기 과거·24시간 초과 INSERT 를 거부한다. 🔴 downgrade 는 행이 있으면 거부한다(journal 을 잃으면 쓴 키로 다시 전송될 수 있다). 이 트리거를 완화하지 마라(`sending` 행의 키를 바꾸면 재시도가 새 요청으로 보여 이중 전송된다)
- **설계**: `docs/design/1440-intent-gateway-contract.md`
- **HTTP 라우트 (ROB-1461)**: `POST /execution-intents/children`, `GET /execution-intents/children/<key>`, `GET /execution-intents/intents/<id>`, `GET /execution-intents/intents/<id>/fills`, 그리고 hk 5441 의 읽기 전용 목록 `GET /execution-intents/intents?account=upbit_live&open=true`. 런북 `docs/runbooks/execution-intent-gateway.md`. 계약 픽스처 `tests/fixtures/fillwire_e1/`(fillwire 원본 SHA 는 `SOURCE.md`)

**HTTP 라우트 계약 (ROB-1461)**:
- `GET .../intents/<id>/fills` 는 저널 submit/amend 주문번호 + KST 거래일에 결속된 커밋 원장만 읽는다. `execution_ledger_in_effect()` + ROB-1379 supersede 적용, 누적량은 반환 qty 합계다. 계좌번호/raw payload 없음. `fill_id` 는 원장 id 문자열, `committed_at` 은 커밋 후 보이는 저장 `created_at`(정확한 COMMIT 시각 아님).
- 🔴 `app.main` 에 마운트하지 마라 — 공개 프록시 뒤에 있다. 라우트는 별도 프로세스(`app/execution_intent_gateway_server.py`)만 서빙하고, `scripts/run_execution_intent_gateway.py` 는 숫자 loopback 주소가 아닌 호스트(`localhost` 이름 포함)를 exit 2 로 거부한다. 운영자가 수동으로 띄운다(스케줄러·유닛·재시작 정책 없음).
- 🔴 게이트 순서: `EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED`(기본 false, 꺼지면 DB 접근 전 404) → 토큰(미설정 403, 오류 401) → 본문 검증(`parse_child_request`, 미지 필드 거부) → E1 `handle`. confirm 헤더가 본문 `idempotency_key` 와 정확히 같을 때만 `confirm=True` 이고 그 외는 E1 의 `confirm_required` 다. E1 env 게이트 `EXECUTION_INTENT_GATEWAY_ENABLED` 는 별도로 유지된다.
- 🔴 조회는 `READ ONLY` 트랜잭션이고 쓰기·잠금·브로커 호출이 없다. 저널과 레저 증거만 읽으며 `uncertain`/`sending` 은 양성 증거가 없으면 `view: null` 이다. 레저 행 부재를 "주문 없음"으로 답하지 마라(레저 행은 전송 후 기록된다). soft cancel 은 종결 증거가 아니다. 🔴 lineage 의 주문을 말하는 곳은 `lineage_orders` 하나뿐이다 — 리더가 체결을 읽는 주문과 종결이 읽는 주문이 같은 목록에서 나온다. 주문은 (선행 0 제거한 번호, KST 거래일)이고 submit/amend 만 주문을 만든다. 이 키를 번호만으로 줄이거나 정규화를 빼지 마라 — 재사용 번호의 과거 체결이 살아 있는 주문을 종료로 보고하거나 체결이 누락된다. 🔴 `filled_qty` 는 `execution_ledger` 체결의 lineage 누적이고, 종결은 마지막 submit/amend 가 만든 주문의 자기 체결을 저널 수량과 비교해서만 판정한다. 🔴 `attributed_fill_qty` 는 종목 전체 보유 변화를 나눈 추정치라 주문 증거가 아니다 — 종결·`filled_qty` 에 쓰지 말고, 실행 원장보다 크거나 판독 불가면 `fill_evidence_conflict` 로 `view: null` 이다(`_derive_shadow_fill` 은 값이 없으면 전량 체결로 답하므로 여기서 쓰지 않는다). 저널과 레저가 한 주문을 말하지 못하면(재사용 번호·미설명 번호·번호 공유) `order_identity_ambiguous` 다. 🔴 레저가 따라오지 않은 unknown amend 는 이전 주문의 체결·만료·취소 증거로 닫지 마라 — 대체 주문이 살아 있을 수 있다. 불변식 표 J1~J12 와 테스트는 `docs/design/1440-intent-gateway-contract.md`.
- **`exposure` 블록 (hk 6066, 6033 K2)**: `GET /intents/<id>` 응답에 추가형 읽기 전용 필드 `exposure` 가 붙는다(kis_mock·upbit_live 둘 다, 기존 필드·순서·값은 바이트 동일). 구현 `app/services/execution_intent_gateway/exposure.py`(순수, DB·브로커·게이트웨이 import 없음). `counted` 는 캡 판정이 쓰는 값 그대로다 — kis_mock 은 `decisions._exposure_by_order`(주문별 high-water), upbit_live 는 `upbit_decisions.sent_exposure`(정확한 decimal 문자열) — 그래서 `remaining`(= 캡 − counted, 0 미만 없음)은 캡 검사가 실제로 거부하는 경계와 같다. 🔴 **D-4: 확정 취소는 노출을 풀지 않는다.** `release` 는 항상 `"none"` 이고, 주문별 `cancel_evidence`(`broker_terminal`·`ledger_fill_qty`·`confirmed_cancel_no_fill`·`reason`)는 관측일 뿐 `counted`/`remaining` 에 영향이 없다. `confirmed_cancel_no_fill=true` 는 kis_mock 은 원장 `cancelled` + `broker_cancel_confirmed=true` + 그 lineage 주문들의 in-effect 체결 0 + 원장 행의 체결 추정치가 체결과 모순 없음, upbit_live 는 최종 브로커 상태 `cancel` + 브로커 executed 0 + 원장 체결 0 일 때만이다. 증거 부재·모호(원장 행 둘, 주문 식별 모호, 미확인 amend, soft cancel, shadow)는 false 와 닫힌 `reason` 이며 추측하지 않는다. upbit v2 매도는 수량 캡만 있어 `cap.max_notional_krw`·`remaining.notional_krw` 가 `null` 이다(B7). v3 레벨 플랜 매도는 수량과 명목 캡을 둘 다 노출한다. 캡 판정 함수·`LOCKED_ENVELOPE`·저널 트리거는 바뀌지 않았다(`tests/services/execution_intent_gateway/test_intent_exposure.py` 가 블록 생성 전후 `decide` 결과 동일을 검증). 해제 구현(K9)은 별도 결정(D-4)이다. fillwire E2 클라이언트가 응답 모르는 필드를 거부하면 그쪽 계약 테스트 갱신이 필요하다(이 레포 밖). **`broker_final_filled_qty` (hk 8004)**: `orders[].cancel_evidence` 에 두 키가 더해졌다 — `broker_final_filled_qty`(정확한 수량 문자열 또는 `null`)와 `broker_final_filled_qty_reason`(값이 있으면 `null`, 없으면 닫힌 사유). 이 값은 추측이 아니어야 하므로 모르면 `null` 이다 — Fillwire hk 7465 는 이것이 아니라 아래 `ledger_filled_qty_lower_bound` 로 의존 매도 수량을 정한다. 🔴 **모르면 `null` 이고 사유를 낸다 — 0 으로 채우지 않는다, 그리고 체결 통지가 없다는 것은 체결이 없었다는 증거가 아니다.** upbit_live 는 주문 조회가 최종 상태(`done`/`cancel`)일 때 브로커 `executed_volume` 이 값이다 — 브로커 자신의 진술이므로 `"0"` 도 진짜 답이다(원장이 브로커보다 크면 `fill_evidence_conflict`, 작으면 원장이 늦은 것일 뿐). kis_mock 은 DB 안에 주문 단위 브로커 총계가 **없다**: execution ledger(in-effect) 행은 브로커 체결 통지라 하한일 뿐이고(아직 적재되지 않은 통지는 그저 없을 뿐), 원장 행의 `filled_qty` 는 보유 변화 추정이며 기록이 없는 행은 기본값 0 이다. 그래서 값은 한 경우에만 나간다: lineage 가 주문 하나만 냈고(정정 없음) 원장이 **증명하는** 체결(아래 `ledger_filled_qty_lower_bound` 의 하한: 브로커 누적 행 또는 가장 큰 단일 통지)이 주문 수량과 같을 때(체결은 주문을 넘을 수 없으므로 수량이 곧 최종이다, 값은 그 수량). 통지를 더한 합으로는 판정하지 않는다 — 절반만 체결된 주문을 두 producer 가 적으면 합이 주문 수량이 되어 최종으로 서빙되기 때문이다. 브로커가 확인한 취소·만료·부분 체결은 총계를 열어 두므로 `null` 이고 관측된 하한은 `ledger_fill_qty` 에 남는다. 사유 어휘: kis_mock `ledger_row_ambiguous`·`order_identity_ambiguous`·`no_ledger_evidence`·`replacement_unseen`·`replacement_fills_unproven`(정정이 대체 주문을 냈다 — 앞 주문의 체결은 열려 있다)·`fill_evidence_conflict`·`expiry_not_broker_evidence`(`expired` 는 레거시 DAY·Q-46 처럼 브로커 원본 없는 로컬 분류일 수 있다)·`cancel_fill_total_unrecorded`(확인된 취소는 얼마나 체결됐는지 말하지 않는다)·`broker_terminal_unproven`, upbit_live `no_order_evidence`·`shadow_order`·`broker_terminal_unproven`·`fill_evidence_conflict`. 이 키는 `counted`·`remaining`·`release` 와 캡 판정에 영향이 없다(D-4 그대로). 테스트 `test_intent_exposure.py` 의 hk 8004 절. **`ledger_filled_qty_lower_bound` (hk 8004, 설계 세션 결정 r869191semr)**: 같은 `cancel_evidence` 에 세 키가 더해졌다 — `ledger_filled_qty_lower_bound`(정확한 수량 문자열 또는 `null`)·`ledger_filled_qty_lower_bound_basis`(값이 있으면 `"execution_ledger_fill_notices"`, 없으면 `null`)·`ledger_filled_qty_lower_bound_reason`(값이 없을 때만 닫힌 사유). 이 값은 그 주문 lineage 가 execution ledger 에서 **증명하는** 체결 수량이며 **명시적으로 하한**이다: 아직 적재되지 않은 체결은 그저 없을 뿐이므로 브로커는 더 체결했을 수는 있어도 덜 체결했을 수는 없다. kis_mock 은 주문마다 `max(브로커 누적 행(reconciler/manual_import), 가장 큰 단일 websocket 체결 통지)` 이고 **통지를 더하지 않는다**: fillwire 와 in-app 모니터가 한 체결에 서로 다른 `fill_seq` 를 만들어(ROB-1379) reconcile 이 주문을 부킹하기 전에는 한 체결이 두 행일 수 있고, 같은 크기의 부분체결 둘과 한 체결의 중복 기록은 구별되지 않으므로 합은 두 배가 될 수 있다(그래서 값이 작아질 수 있다). `fill_floor_by_order_day`(query.py)가 이 값을 만들고 기존 `executed_by_order_day`(종결 판정용 합)는 바뀌지 않았다. upbit_live 는 그 uuid 의 원장 체결(ROB-1379 중복 제거 뒤)이며 브로커가 그 주문을 읽은 곳에서는 브로커의 executed volume 이 상한이다(읽은 시점의 값이라 이후 체결보다 작을 수는 있어도 크지는 않다; 최종 상태로 읽었는데 원장이 더 크면 충돌). 🔴 한계: 브로커가 읽은 적 없는 upbit 주문은 원장 값만이라 두 websocket producer 가 한 거래를 둘로 적은 경우를 배제하지 못한다(Upbit producer 의 `fill_seq` 유도는 이 레포 밖의 Go 쪽이라 검증하지 않았다). 그래서 Fillwire 는 의존 매도 수량을 **이 하한으로만** 정할 수 있고 적게 팔 수는 있어도 많이 팔지는 않는다. `"0"` 도 진짜 하한이다(최종 0 이 아니다). `broker_final_filled_qty` 는 브로커 총계가 증명되기 전까지 계속 `null` 이다 — 별도 필드로 둔 이유다. 값이 `null` 인 것은 체결을 그 주문에 확실히 귀속할 수 없거나 증거가 없을 때뿐이다: kis_mock `no_ledger_evidence`(증거에 하한이 실리지 않음 — 0 이 아니라 모름)·`ledger_row_ambiguous`·`order_identity_ambiguous`(정정이 번호를 유지해 같은 주문이 두 번 나열되는 경우 포함)·`replacement_unseen`·`fill_evidence_conflict`(주문 수량보다 큰 증명된 체결 = 재사용된 번호의 체결), upbit_live `no_order_evidence`·`shadow_order`·`fill_evidence_conflict`(브로커가 최종 상태로 읽은 주문의 executed volume 보다 원장이 많다). 원장 행의 `filled_qty` 추정치는 하한에 쓰지 않는다. `counted`·`remaining`·`release` 와 캡 판정에는 영향이 없다(D-4 그대로). kis_mock 브로커 주문 단위 총계(주문 이력) 증거원은 후속 hk 8029 다. 테스트 `test_intent_exposure.py` 의 hk 8004 하한 절.
- 🔴 **게이트웨이 후속 검사**: `KisMockForwarder` 는 amend/cancel 마다 게이트웨이 저널 행을 확인하고 capability 를 발급한다. 이 발급 경로와 게이트웨이의 계좌·intent·대상 키·브로커 주문번호·레저 correlation 바인딩은 유지된다. hk 3741 결정 이후 하위 KIS mock 주문 경로는 capability 를 요구하지 않는다.
- 🔴 **코디네이션 라우트는 미설치다**: `set_kis_mock_coordination_route_provider` 호출자는 없다. hk 3741 이후 일반 KR mock submit/cancel 은 이 라우트에 의존하지 않는다. 코디네이터·증거 저장소와 기존 claim 복구는 남아 있다.
- cancel 은 `broker_cancel_confirmed` 가 true 일 때만 `accepted` 다. KR mock amend 는 hk 3745까지 차단된다. E1은 기존대로 child 를 먼저 저널에 기록한 다음 `kis_mock_modify_unavailable`을 받으며 이를 `uncertain`으로 기록할 수 있다. E1 변경은 hk 3745에 미룬다(은퇴 검토 hk 3742).

**계약**:
- 🔴 `EXECUTION_INTENT_GATEWAY_ENABLED` 정확히 `true` + 호출별 `confirm is True` 이중 게이트. 둘 다 DB 접근 전에 거부한다.
- 🔴 journal 행(`sending`)이 **브로커 호출 전에 커밋**된다. 같은 키는 첫 결과를 반환하고 다시 보내지 않는다. 다른 payload 의 같은 키는 `conflict` 다. 예외·실패 결과·결과 기록 실패는 전부 `uncertain`/`sending` 으로 남고 재전송하지 않는다. 브로커 결과의 `retry_allowed` 는 권한이 아니다.
- 🔴 상한은 intent 가 지금까지 보낸 전부를 묶는다(주문별 high-water mark, `refused`와 주문 미생성이 입증된 `not_sent`만 제외). cancel 은 체결 증거가 없으므로 상한을 풀지 않는다. 건별 notional 은 `LOCKED_ENVELOPE.max_single_notional_krw` 도 넘지 못한다. 이 상수를 gateway 쪽에서 넓히지 마라.
- amend/cancel 대상은 journal 의 idempotency key 로만 지정한다. Go 가 브로커 주문번호를 넘길 수 없으므로 같은 intent 가 보낸 주문에만 작용한다.
- submit/amend 는 기존 `review.kis_mock_runner_control` 이 `ACTIVE` 일 때만 허용하고 읽기 실패는 차단이다. 🔴 cancel 은 kill·만료·상한을 보지 않는다(ROB-1440 운영자 계약). 이 예외는 gateway 경로에만 있고 runner 의 `mutation_permission` 표는 바뀌지 않았다. 단, 나중 child 가 `sending`/`uncertain` 이면 대상 주문번호를 믿을 수 없으므로 그 주문의 cancel 도 `target_superseded` 로 거부하고 reconcile 을 기다린다.
- 체결은 여기에 기록하지 않는다. `accepted` 는 체결이 아니며, 기존 레저와 reconcile 이 그대로 권한자다.
- 하위 가드는 우회하지 않는다. KR/US mock place 는 제공된 `idempotency_key` 를 `kis_mock` 범위로 전송 전에 예약하고, 공개 MCP mock 주문은 live와 같은 주문 내용·거래일·`rung` 파생 키도 예약한다. 귀속 신호 커밋과 기존 확인은 유지한다. KR mock 취소는 자기 원장과 확인된 잔량을 요구하며 capability 나 coordinator lease 는 요구하지 않는다. KR mock 정정은 hk 3745까지 거부한다 (`hk:doc decision/2026-11-09/kis-mock-like-live`).

**v3 의도 — daily_plan 행 결속과 행별 대체 (hk 6991, 설계 `docs/design/6939-autonomous-strategy-orders.md` §1.3·§5, N2)**:

- **발급기**: `app/services/execution_intent_gateway/plan_issuer.py`. `daily_plan.executable_markets` 에 있는 시장의 `executable` 헤드, `PUBLISHED` 버전, `execution_state='executable'` 행만 읽고(`daily_plan.store.read_issuable_row`, 닫힌 거부 `market_not_executable`/`version_not_found`/`version_not_published`/`head_not_executable`/`row_not_found`/`row_not_executable`), 불변 v3 의도 하나를 만든다. 진입(`new`/`add`) 행과 익절(`trim`) 행은 각자의 의도이며 값은 결속된 행에서만 복사한다(진입은 `price_at_or_below` 무효화 가격 필수). 🔴 지금 발급 가능한 계좌는 `kis_mock`·KRX 뿐이다 — 다른 계좌·venue 는 `account_not_supported`/`venue_not_supported` 로 거부하며 이 변경은 어떤 live 계좌도 열지 않는다. 예산은 승인 수량 − 원장으로 확인된 이전 체결(`prior_filled_quantity`)이고 v2 로 리셋되지 않는다.
- **스키마**: `ExecutionIntentV3`(v1 필드 + `plan`: `plan_head_id`·`plan_version`(= `daily_plan_versions.seq`)·`row_key`·`account_ref`·`venue`·`session`·`action`·`invalidation_price_krw`). `LOCKED_ENVELOPE`·`MAX_INTENT_NOTIONAL_KRW`(5,000,000) 와 v1 상한은 그대로 묶는다. 마이그레이션 `20261127_hk6991_intent_v3`(열 추가·CHECK 교체·인덱스, FK 없음 — 헤드는 append-only). downgrade 는 v3 행이 있으면 거부한다.
- 🔴 **행별 잠금**: (계좌, 정규화 심볼, venue) 키의 트랜잭션 advisory lock(`app/services/daily_plan/row_lock.py`) 을 daily_plan 발행이 **실행 필드를 바꾸는 행**에, E1 예약이 예약 트랜잭션 안에서, pre-send hook 이 첫 송신이 끝날 때까지 잡는다. 순서는 이 잠금 아래 커밋 순서로만 정하며 타임스탬프는 판정에 쓰지 않는다. 다른 행만 바꾸는 발행과 `fill` 버전은 대체가 아니다(`fill` 버전이 실행 필드를 바꾸면 발행이 `fill_version_changes_execution` 으로 거부된다).
- 🔴 **거부**: 예약(키 재생·충돌 판정 뒤)과 pre-send 재확인 모두 그 행이 바뀐 최신 seq > 의도의 `plan_version` 이면 `plan_version_stale`, 같은 (계좌, 심볼, venue) 의 다른 v3 의도에 `sending`/`uncertain` 이나 원장 종결 증거(`kis_mock_order_ledger` 의 `reconciled`/`cancelled`/`expired`) 없는 주문이 있으면 새 submit 은 `prior_intent_unsettled` 다. 예약 시점 거부는 `refused` 행, pre-send 거부는 `not_sent`(증명된 미전송)이다. cancel 은 이 검사를 받지 않는다(구버전 주문은 계속 취소 가능). hook 이 실행되지 못하면 행은 `sending` 으로 남고 재전송하지 않는다. plan guard 가 없는 게이트웨이·저장소는 v3 submit/amend 를 보내지 않는다(`plan_guard_unavailable`).
- **저널 트리거**: `not_sent` 는 v2 는 기존 닫힌 목록, v3 는 `plan_version_stale`·`prior_intent_unsettled`(`plan_binding.V3_NOT_SENT_REASONS`, 테스트가 고정) 로만 허용한다. 나머지 트리거 본문은 hk 5441 그대로다.
- **테스트**: `tests/services/execution_intent_gateway/test_plan_version.py`(§5.2 R1·R1b·R1c·R2, 가짜 브로커 spy), `test_plan_issuer.py`, `test_plan_version_db.py`(CI). 새 forwarder·스케줄러·게이트 완화 없음.

**v3 의도 — level plan 버전 결속 (hk 8004, 방향 `decision/2026-12-02/score-plan-trigger-retro-loop` §2d)**:

level plan(`public.level_plans`, hk 7464/8002/8003)의 한 버전 행 하나가 불변 v3 의도 하나가 된다. hk 8004 당시 계좌는 `kis_mock`·KRX·`krx_regular` 한 곳뿐이었다. 이후 live 범위는 아래 hk 8352·8459·8500 절에서 따로 정한다(게이트·`LOCKED_ENVELOPE`·`MAX_INTENT_NOTIONAL_KRW`·계좌 가드 변경 없음). 발급기는 새 주문을 보내지 않는다. 기존 모의 주문의 취소는 아래 규칙을 따르며 Upbit live 발급기는 취소도 보내지 않는다.

- **구성**: `app/services/execution_intent_gateway/level_plan_issuer.py`(순수 `check_row`·`build_level_plan_intent` + `issue_level_plan_intent`), `level_plan_source.py`(SELECT 전용 읽기), 스키마 `LevelPlanBinding`/`LevelPlanIntentV3`(`app/schemas/execution_intent.py`; 🔴 `PlanBinding`·`ExecutionIntentV3` 는 바뀌지 않아 기존 daily_plan v3 의도의 `contract_digest` 가 그대로다 — 핀 테스트), 마이그레이션 `20261202_hk8004_level_intent`(추가형: `level_plan_id`·`level_plan_batch_id`·`scoring_run_id`·`level_plan_side` 열, v3 shape CHECK 를 두 결속의 배타적 OR 로, "v3 전용 열" CHECK 에 새 열 포함; 저널 가드·그랜트 변경 없음, downgrade 는 level plan 의도가 있으면 거부).
- **결속**: 의도는 `scoring_run_id`·batch id·plan row id·plan 버전·symbol·side(buy)를 저장한다. 계획 버전·계좌 참조·venue·세션·무효화 가격은 v3 락 정체성 열(`plan_version`·`plan_account_ref`·`plan_venue`·`plan_session`·`invalidation_price_krw`)을 그대로 쓰므로 daily_plan 결속과 level plan 결속이 **같은 행별 락**(`daily_plan.row_lock`)에서 직렬화된다. 계좌 참조는 `derive_account_ref("kis_mock", settings.kis_mock_account_no, secret=SECRET_KEY)` 이고 만들 수 없으면 `account_unassigned` 로 거부한다(상수를 만들지 않는다). 모든 값은 행 사본이며 행이 원천이다.
- **받는 형태는 hk 8003 매수 규칙 하나다**: 트리거 `ask_at_or_below` + 주문 가격 방법 `limit_at_plan`(`trigger_rules.BUY_TRIGGER_KIND`/`BUY_PRICE_METHOD`, 테스트가 리터럴을 고정). 수치는 `price_lower`=매수 지정가, `price_upper`=매수 상한이다. 승인된 Upbit v3 예외의 실제 주문가는 아래 hk 8500 절에 따른다. hk 8002 형태 `price_at_or_below` 는 호가를 지목하지 않아 "주문을 시작하지 못한다"(hk 8003 이전 행의 형태다; hk 8024 부터 보유 종목은 이 형태가 아니라 `reduce` 행을 받는다) — 매수로 행동할 대상이 아니므로 `trigger_not_supported` 로 거부한다. 다른 방법과 짝지은 `ask_at_or_below` 는 `price_method_not_supported`.
- **거부(닫힌 목록 `REFUSAL_CODES`, 저장 0)**: `row_not_active`(watch)·`row_not_v2`(v2 열 NULL)·`scoring_run_missing`·`account_type_not_mock`·`market/venue/session/side/horizon/trigger/price_method_not_supported`(`reduce` 행 — hk 8003 감축 규칙, 보유 종목에 hk 8024 가 쓴다 — 은 매수 발급기(`check_row`)가 받지 않는다: 감축 의도의 발급은 아래 hk 8063 이다)·`symbol_invalid`·`price_not_whole_krw`·`price_zone_invalid`·`invalidation_not_below_limit`·`quantity_not_whole`·`notional_cap_exceeded`·`row_expired`·`calendar_unknown`·`session_closed` 등. 코드마다 테스트가 있다.
- **대체된 버전은 아무것도 발급하지 않는다**: 같은 (market, symbol)에 더 높은 `plan_version` 이 있으면(활성이든 watch 든. hk 8003 부터 `plan_version` 은 주문이 하는 일이 바뀔 때만 오른다 — 같은 계획을 다시 말하는 배치는 새 행을 저장하되 버전을 유지한다) `plan_version_stale` — 저장도 읽기도 취소도 없다. 게이트웨이는 같은 규칙을 예약 시점과 pre-send 에서 다시 적용한다(`SqlPlanFacts.latest_change_seq` 가 level plan 의도에는 `max(plan_version)` 을 읽는다; 거부는 daily_plan 과 같은 `plan_version_stale`/`not_sent`). `insert_batch` 는 행별 락을 잡지 않는다 — 발급과 새 버전 저장이 경합하면 이전 버전의 주문이 전송 직전까지 갈 수 있고, 그 주문은 아래의 상태 읽기와 `prior_intent_unsettled` 가 다음 버전의 발급·제출을 막는다.
- **결정성 (같은 트리거 두 번 = 전송 한 번)**: 의도 id 는 (market, symbol, plan_version, KST 발급일)의 함수다 — **plan 행이 아니라 실행 정체성**이다. 같은 계획을 다시 말하는 배치(같은 버전의 새 행)로 온 트리거는 같은 트리거이므로 같은 의도로 풀린다(의도는 처음 발급된 행에 결속, 이후 행은 저장된 의도를 그대로 돌려준다; 행 id 를 키로 쓰면 두 번째 의도가 만들어져 첫 의도의 작업 중 주문을 '이전 주문'으로 읽고 취소한다). 내용은 (행, 그 날, 이전 체결)의 함수이며 `expires_at = min(plan 만료, 그 날 KRX 세션 종료)`(시계가 아니다, 24시간 창 안). 같은 (plan, 날)의 의도가 이미 있으면 재계산하지 않고 저장된 것을 돌려준다. 진입 주문의 저널 키는 `lps:<intent_id>` — **의도만의 함수**이고 트리거 이벤트 id·수신 시각·호가에 의존하지 않으므로 중복 전달·재연결 재전송이 같은 키로 E1 저널에 닿아 첫 답이 재생된다(`trigger_child`). 다른 키로 다시 감지된 트리거는 의도 캡(`quantity_cap_exceeded`)에 막힌다. `max_quantity` 는 정확히 행 수량(나머지 처리 후)이다.
- **기존 주문은 읽고 나서만, 그리고 보낼 수 있는 취소만 취소·교체한다**: 같은 (계좌, symbol, venue)의 다른 v3 의도(daily_plan 결속 포함)마다 E1 저널과 kis_mock 원장 증거(`query.build_reconciliation`, `SqlLedgerEvidenceReader`)를 읽는다. 상태를 모르면(`sending`/`uncertain`/원장 증거 없음) `prior_order_status_unknown` — 취소 0·발급 0. 🔴 **취소 대상은 level plan 의도의 주문뿐이다.** 다른 결속(daily_plan)의 작업 중 주문은 보고만 한다 (`prior_order_working`, `detail.blocked[].reason="other_binding"`, `cancels=[]`). 🔴 **포워더가 거부할 취소는 보내지 않는다**: 포워더가 거부한 취소(`followup_*`)도 저널에 `uncertain` 으로 남고 같은 결정적 키는 다시 보내지지 않으므로, 이전 의도가 영원히 미해결로 읽혀 그 종목이 `prior_order_status_unknown` 에 묶인다. 그래서 `cancel_blocker` 가 원장이 이미 증명할 때만 취소를 보낸다 — 그 lineage 의 원장 행이 정확히 하나(= 게이트웨이 자기 주문), `OPEN_LEDGER_STATES`(`submitted`/`accepted`/`pending`/`fill`), 저널의 주문 번호와 같은 번호, 남은 수량이 있음(`fill` 은 추정 체결이 주문 수량 미만). 아니면 `ledger_row_missing`·`ledger_row_ambiguous`·`ledger_row_not_open`·`ledger_order_number_mismatch`·`remainder_unknown`·`order_not_numbered` 와 함께 `prior_order_status_unknown`(원장이 아직 쓰이지 않은 주문을 취소하지 않는다). 한 주문이라도 막히면 아무 주문도 취소하지 않는다(부분 교체는 누구에게도 도움이 되지 않는다). 테스트가 `cancel_blocker is None ⇒ followup_refusal is None` 을 실제 `followup_refusal` 로 고정한다. 상태 읽기가 필요 없는 거부(`intent_invalid` 등)는 취소 전에 먼저 판정한다(발급할 수 없는 의도가 작업 중 주문을 대가로 치르지 않는다; 이 사전 판정은 남은 수량을 **한 주**로 두고 build 하므로 규칙 버전·가격·스키마는 취소 전에 걸러지고, 한 주도 상한을 넘는 지정가는 어떤 체결로도 풀리지 않으므로 취소 전에 거부된다. 실제 남은 수량의 명목 상한만 마지막 build 에서 판정한다 — 이전 주문의 체결이 수량을 줄일 수 있기 때문이다). 작업 중 취소 가능한 주문이 있으면 결정적 키(`lpx:<intent_id>:<대상 키 해시>`)의 취소 하나를 게이트웨이로 보내고(재전송은 재생) 발급은 하지 않는다(`prior_order_working`). 🔴 저널의 "cancel accepted" 는 정산이 아니다 — 원장이 정산(`ledger_row_settled`: `reconciled`/`expired` 또는 브로커 확인된 `cancelled`)을 보여야 하며 아니면 `prior_intent_unsettled`(게이트웨이가 같은 사유로 새 제출을 거부하는 것과 같은 규칙). 정산된 뒤에야 나머지 처리: 같은 배치 session date 의 earlier level plan 의도의 **execution ledger 체결**(`filled_qty`, 추정치 `attributed_fill_qty` 가 아니다)이 새 의도 수량에서 빠지고, 알 수 없으면 0 이 아니라 거부다. 알려진 한계: 게이트웨이가 취소를 거부(`refused`)하면 그 키는 같은 답을 재생한다(그 경우는 위 사전 조회가 이미 걸러 낸다).
- **드라이 재생**: `uv run python -m scripts.level_plan_intent_replay --plans <level-plans/v2 응답> --account-ref acct_… --now <ISO+offset> [--events FILE] [--expect-sends N]` — 실제 발급기·게이트웨이를 메모리 저널·메모리 원장·세지만 보내지 않는 forwarder 위에서 돌려 중복·재연결·새 버전·정산을 재생하고 전송 수를 출력한다. DB·브로커·환경 변경 없음, 스케줄러 없음.
- **테스트**: `tests/services/execution_intent_gateway/test_level_plan_issuer.py`(결속 저장·코드별 거부·대체·결정성·상태 읽기 후 취소), `test_level_plan_trigger.py`(실제 게이트웨이: 중복·재연결·다른 키·대체·pre-send 경합·취소 후 교체), `test_level_plan_replay.py`(CLI), `test_level_plan_migration.py`(CHECK 를 SQLite 로 평가), `test_level_plan_intent_db.py`(CI: SQL 읽기·CHECK·SQL 가드).

**v3 의도 — level plan 발급 라우트와 만기 규칙 (hk 8214)**:

hk 8004/8063 발급기를 loopback 라우트에서 부른다. 게이트·`LOCKED_ENVELOPE`·`MAX_INTENT_NOTIONAL_KRW`·E1 insert 트리거(24시간 상한)는 그대로이고 원래 계좌는 `kis_mock`/KRX 이다(hk 8352 부터 `kis_live`/KRX, hk 8459 부터 `kr_nxt` live 매수, hk 8500 부터 승인된 `upbit_live` 행도 같은 라우트가 발급한다 — 아래 각 절). 라우트는 새 주문을 보내지 않는다(모의 발급기의 자기 작업 중 주문 취소는 기존 규칙을 따른다).

- **plan guard 배선**: 서빙 게이트웨이(`get_intent_gateway`)가 `SqlPlanGuard` 를 게이트웨이와 `SqlAlchemyGatewayStore` 양쪽에 건다. 이전에는 둘 다 없어서 모든 v3 submit/amend 가 `plan_guard_unavailable` 로 거부됐다(`store.py`). 예약(저장소 트랜잭션 안)과 송신 직전(게이트웨이) 두 곳의 판정은 그대로다.
- **라우트** `POST /execution-intents/level-plans/{plan_id}/versions/{version}/intents`: 게이트는 `ROUTE_ENABLED`(404) → 토큰(403/401) → `EXECUTION_INTENT_GATEWAY_ENABLED` 정확히 `true`(403 `gateway_disabled`) → confirm 헤더 `lp:<plan_id>:<version>`(403 `confirm_required`) → 본문 검증(닫힌 본문, 미지 필드 422), 모두 DB 접근 전이다. 본문은 `position`·(reduce) `delivery`·`legs[{leg, sellable, quote}]` 뿐이고 계좌·가격·수량을 이름 붙일 수 없다. 계좌 참조는 서버가 설정의 kis_mock 계좌에서 유도한다(`account_unassigned`). 응답 200 의 `intents[]` 는 레그마다 `issued|existing|refused`(+ 닫힌 `REFUSAL_CODES` 사유)와 `intent_id`·`journal_key`(`lps:<intent_id>`)·`expires_at`·`order_price` 이다. plan 없음/버전 불일치는 404, 레그 중복은 422, 저장소 장애는 503(추측하지 않는다).
- **멱등**: 의도 id 는 (market, symbol, plan_version, KST 발급일, 레그)의 함수이므로 같은 날 같은 버전을 다시 발급하면 같은 id 의 저장된 의도(`existing`)를 돌려주고 두 번째 의도를 저장하지 않는다. 대체된 버전(같은 시장·종목의 더 높은 `plan_version`)은 `plan_version_stale` 로 거부되고 아무것도 저장하지 않는다.
- **만기 규칙**: 의도의 `expires_at` = min(plan `valid_until`, **발급일(KST)의 KRX 정규장 마감**) (`kr_nxt` NXT 의도는 아래 hk 8459 의 세션 끝). plan 은 5세션 유효하지만 의도는 그 날 마감까지이고 24시간을 넘지 않아 E1 트리거를 바꿀 필요가 없다. plan 이 active 인 동안은 다음 세션 날짜에 다시 발급해 새 의도(새 id, 그 날 마감 만기)를 얻는다. 휴장일·달력 미상·마감 시각 이후 요청은 `session_closed`/`calendar_unknown` 거부이고 의도를 저장하지 않는다.
- **테스트**: `tests/services/execution_intent_gateway/test_level_plan_http_route.py`(plan guard 배선, 라우트로 v3 submit 이 forwarder 에 도달, 멱등·대체·게이트, 세션 경계·휴장·다음 세션 재발급). `test_http_route.py` 의 닫힌 라우트 목록에 이 라우트 하나가 더해졌다.
- **kis_live 발급과 최종 체결 기록 (hk 8352, hk 8274 연결)**: hk 8274 는 `kis_live` 발급기와 규칙 A 기록기를 만들었지만 부르는 곳이 없었다. 이 변경이 두 곳을 잇는다. 🔴 어느 쪽도 E1 KIS live 게이트(`EXECUTION_INTENT_GATEWAY_KIS_LIVE_ENABLED`), `LOCKED_ENVELOPE`, 상한, 손실매도 가드, 호출별 confirm, 리컨사일러(hk 8322)를 바꾸지 않는다 — 게이트가 꺼져 있으면(기본) `SqlAlchemyGatewayStore.store_intent` 가 live 의도를 `IntentNotStorable(kis_live_disabled)` 로 거부하고, 발급기는 이를 닫힌 거부 `kis_live_disabled` 로 바꾼다(hk 8353: 라우트는 아무것도 저장하지 않고 200 `refused / kis_live_disabled` 로 답한다. 503 이 아니다 — Fillwire 는 200 이 아닌 답을 불명으로 읽는다). 같은 저장소가 말하는 `strategy_not_live` 도 같은 이름의 닫힌 거부이고, 그 밖의 저장 거부(만기 창 밖)는 `intent_invalid` 이다. CLI 는 게이트를 읽지 않는다.
  - **라우트의 계좌는 저장된 plan 행이 정한다.** `account_type == "live"` 인 행이고 라우트에 live 의존성(`IssueDeps.live`)이 있으면 `kis_live`, 그 밖의 모든 행은 이전과 바이트 단위로 같은 `kis_mock` 경로다(live 행인데 live 의존성이 없으면 이전처럼 `account_type_not_mock`). 본문은 여전히 닫혀 있어 `account`·`account_ref`·`account_type` 을 담으면 422 이고 아무것도 저장하지 않는다. 호출자는 계좌를 이름 붙일 수 없다.
  - **같은 발급기, 같은 거부 코드**: 레지스트리 단계는 `SqlLiveFacts.strategy_live(strategy, market="kr")` 로 읽어 `live` 가 아니면 `strategy_not_live`, 읽지 못하면 `strategy_unavailable`. 현금은 실계좌 주문가능현금(`KisLiveCashReader`, hk 8027 규칙: 모르면 `cash_unknown`)이고 계좌 잠금은 live 계좌 참조 단위다. 계좌 참조는 `KisLiveForwarder` 가 예약 시점과 송신 직전에 비교하는 `configured_account_reference` 와 같은 함수(`kis_live_account_ref`)이며 풀 수 없으면 `account_unassigned`. 이전 live 주문은 취소하지 않고 규칙 A 사실이 없으면 `prior_intent_unsettled` 이다.
  - **최종 체결 기록 CLI** `python -m scripts.kis_live_final_fill [--dry-run|--commit] [--lookback-days N]`(기본 미리보기, 기본 7일·최대 30일): 최근 N일의 `kis_live`·KRX 의도의 submit 자식 중 주문번호가 있고 규칙 A 사실이 아직 없는 주문마다(의도의 `plan_account_ref` 가 지금 설정된 live 계좌 참조와 다르면 `account_mismatch`, 설정된 계좌를 풀 수 없으면 `account_unassigned` 로 건너뛰고 종료 코드 1 — 브로커 주문번호는 자기 계좌 안에서만 뜻이 있고 기록은 되돌릴 수 없다. 조회 자체도 의도의 계좌 참조(`p2_account_ref`)에 묶는다) `inquire_daily_order_domestic(require_complete=True)` 의 정확한 주문·일 조회를 읽고 `record_final_fill` 을 부른다. 브로커 호출은 그 읽기 전용 조회 하나뿐이다(`InquiryOnlyClient` 가 그 메서드만 노출하므로 주문·취소·정정에 닿을 수 없다). 미리보기는 같은 증명을 거치되 INSERT 만 건너뛰고(`record_final_fill(dry_run=True)`) 읽기 전용 트랜잭션이다. `--commit` 은 주문마다 한 트랜잭션으로 추가 기록한다. 불완전·실패·모호한 조회, 원장과 다른 누적, 주문번호 없음, 사실이 이미 있는데 원장이 달라진 경우(추가 전용이라 새 행으로 교체할 수 없다)는 아무것도 쓰지 않고 항목별 사유와 함께 종료 코드 1 이다. 브로커가 아직 열려 있다고 보여 주는 주문(`order_still_open`)은 `not_yet` 이며 실패가 아니다(종료 코드 0). 출력에는 브로커 주문번호를 싣지 않는다(`root_key` 와 의도 id 만). 스케줄 등록은 없다.
  - **복구 경로와 ledger 합계 (hk 8353, hk 8351)**: 조회 창(`--lookback-days`) 밖의 오래된 의도가 여전히 미정산이면 이 CLI 는 그 주문을 `skipped / outside_lookback_window` 로 나열하고 종료 코드 1 이다(발급기·게이트웨이는 시간 제한 없이 그 주문을 미정산으로 읽으므로 조용히 잊히지 않는다). `--root-key ROOT`(반복 가능)는 창과 무관하게 그 주문 루트만 같은 증명·같은 쓰기로 처리하고, 저널의 live 주문이 아니면 `root_not_found` 로 나열한다. 사실이 이미 있는데 원장이 달라진 주문(`evidence_exists_unsettled`)은 표가 추가 전용이라 여전히 보고만 한다. 규칙 A 의 원장 쪽 합계(`kis_live_final_fill.ledger_filled_qty`)는 주문의 in-effect 행에 ROB-1379 `supersede_provisional` 을 적용한다: 같은 주문을 권위 행(`reconciler`/`manual_import`)이 덮는 websocket 행은 세지 않으므로 websocket+reconciler 로 두 번 기록된 체결도 브로커 누적과 같은 수량이고, 권위 행이 없는 websocket 행은 그대로 더한다. 발급 라운드는 한 계좌만 채운다: `Funding.account`(현금 판독기·잠금이 속한 계좌)와 다른 계좌의 요청은 `account_not_supported`, 한 호출에 사용 가능한 계좌 참조가 둘 이상이면 모두 `account_unassigned` 로 거부한다(live 의도가 다른 계좌의 현금으로 채워질 수 없다).
  - **테스트(hk 8352)**: `tests/services/execution_intent_gateway/test_level_plan_live_route.py`(live 행은 `kis_live` 로 발급, 비-live 전략·읽지 못한 레지스트리·모르는 현금·풀 수 없는 계좌 거부, 본문의 계좌 거부, kis_mock 행 불변, live 의존성 없는 라우트는 이전 동작, 서빙 라우트의 live 배선), `tests/scripts/test_kis_live_final_fill_cli.py`(미리보기는 아무것도 쓰지 않음, 완전한 조회+원장 일치일 때만 기록, 불완전·실패·모호·원장 불일치는 기록 없이 종료 코드 1, 조회 뷰는 조회 메서드만 노출). 저널 읽기 SQL 의 DB 왕복은 CI 이다(`tests/services/execution_intent_gateway/test_live_final_fill_journal_db.py`, hk 8353).

**승인 전략의 Upbit live v3 level plan (hk 8500, `decision/2026-12-05/at-upbit-accumulate-by-strategy` 2–3항, `decision/2026-12-03/at-live-orders-by-approved-strategy`)**:

- **발급**: 같은 라우트는 저장된 행의 `account_type='live'`·`market='upbit'`·venue `UPBIT`·session `crypto_24h`인 매수와 reduce 레그를 `upbit_live` v3 의도로 발급한다. 의도는 plan id·version·batch·scoring run과 계좌 지문에 결속되고 수량은 최대 소수 8자리의 정확한 십진수다. reduce 의 보유·매도 가능 수량은 브로커 계좌에서 읽는다. 만기는 `min(plan valid_until, 다음 KST 자정)`이며 매수 비용은 올림하고 현금 잔고는 내림한다. 발급은 새 주문이나 기존 주문 취소를 보내지 않는다.
- **Upbit 매수 가격 예외 (운영자 결정 ESC 756819 A)**: 새 v3 매수 발급 시 서버가 읽은 5초 이내 최우선 매도호가와 계획 지정가 중 작은 값을 Upbit 호가 단위로 내린다. 호가가 없거나 오래되면 발급하지 않는다. 첫 가격을 intent와 child에 결속하고 재발급은 저장값을 돌려주며 같은 child 키의 다른 payload는 충돌이다. KRX·mock의 `limit_at_plan`과 기존 매수 가격 검사는 바꾸지 않는다.
- **Upbit 감축 발급 방식 (운영자 결정 ESC 756855 B)**: `upbit_live`의 감축 목표와 손절은 `delivery=trigger`만 발급한다. `pre_submit`은 `delivery_mode_unsupported`로 저장 전에 거부하여 목표 주문이 조건이 발화하기 전에 보유 수량을 잠그지 않는다. 첫 발화 가격을 의도에 결속하고 같은 의도의 재발급은 그 가격을 반환한다. 발행기는 기존 live 주문을 자동 취소하지 않으며, 미종결 주문이 있으면 기존 정산 규칙에 따라 다음 발급을 막는다. `kis_mock`의 `pre_submit`과 취소 절차는 그대로다.
- **Upbit 감축 건별 상한 (운영자 결정 ESC 756860 A)**: 계산 수량이 건별 상한을 넘으면 해당 다리 최고가 기준 상한 이내로 소수 8자리까지 내린 한 건만 발급한다. 미발급 수량과 `cap_limited` 사유를 의도와 응답에 보존하며 잔량의 다음 의도는 기존 날짜별 키 규칙을 따른다.
- **권한과 현금**: 행의 전략은 시장 `upbit` 레지스트리에서 `live`여야 한다. 아니면 `strategy_not_live`, 레지스트리를 읽지 못하면 `strategy_unavailable`, 기본 off `EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED`가 정확히 `true`가 아니면 `upbit_live_disabled`로 저장하지 않는다. 매수는 Upbit의 주문 가능 KRW를 읽고 알 수 없으면 `cash_unknown`이다. hk 8027처럼 계좌 지문별 잠금 아래 같은 라운드의 가용 현금과 기존 매수 의도의 예약을 계산하며, 종결과 체결이 증명되지 않은 주문의 예약은 오래되어도 유지한다. 잔고 조회 전후의 예약은 의도별 큰 값을 적용해 조회 중 체결로 풀린 금액을 중복 배정하지 않는다. 신규 매수와 열린 이전 매수의 비용은 각 마켓의 확인된 taker/maker 매수 수수료율 중 큰 값을 포함해 올림하며, 수수료를 모르면 `cash_unknown`이다. 기존 v2 위임장 경로와 외부 주문은 이 발급 잠금에 참여하지 않으므로 그 경로에서 나중에 만든 주문까지 현금을 독점하는 보장은 아니다.
- **예약과 송신**: 저장 후에도 child 예약과 실제 송신 직전에 전략 `live`, 최신 plan 버전, 계좌 kill 행 `upbit_live=ACTIVE`, 설정된 계좌 지문, live 게이트와 호출별 confirm을 확인한다. 레지스트리·발행자·kill 잠금은 실제 송신 경계까지 유지한다. `LOCKED_ENVELOPE` 주문별 상한, 지정가·호가 단위 검사, `PrevalidatedCryptoWire`, 손실매도 가드와 쿨다운을 그대로 적용한다. 실제 child 명목액이 Upbit 최소 주문 금액 미만이면 송신 전에 거부한다. 발급·전송 시 미해결 이전 주문은 새 진입을 막고, 최종 브로커 증거와 유효한 execution ledger 체결이 일치하기 전에는 정산된 것으로 보지 않는다. 미리 발급한 감축 레그라도 같은 버전의 다른 레그 체결량과 자기 최대 수량의 합이 계획 수량을 넘으면 행 잠금 아래 `quantity_cap_exceeded`로 거부한다. 한 claim은 한 번만 보내고 같은 키는 첫 답을 재생하며 결과가 불명확하면 재전송하지 않는다.
- **알려진 한계(hk 8512)**: 같은 버전의 형제 다리가 경합으로 다시 열리는 경우는 fail-closed로 거부하며 재개하지 않는다.
- **알려진 한계(hk 8512)**: Upbit의 400 `insufficient_funds` 응답은 미전송 증명으로 종결하지 않고 fail-closed(`uncertain`)로 남긴다.
- **기존 경로**: hk 5441의 v2 위임장·sleeve 경로와 shadow 동작은 유지한다. v3는 위임장 대신 승인된 전략을 권한으로 쓰며 마이그레이션 `20261205_hk8500_upbit_level_intent`가 v3 Upbit 형태와 미전송 거부를 추가한다. 조회·복구 CLI도 v3 주문의 계좌와 주문 증거를 검증한다. 브로커가 이미 종결(`done`/`cancel`)한 v3 주문의 원장 행이 열린 상태(`accepted`·`pending`·`partial`)이면 복구 CLI는 child를 해결하지 않고 `live_order_ledger_awaits_reconcile`로 남기며, `live_reconcile_orders`가 원장을 종결한 뒤 다음 실행이 증거를 기록한다. 레벨 플랜 보유 행의 매도 예약은 E1이 `upbit_live` 감축 의도로 낸 자기 매도(`live_order_ledger.reason = intent_gateway:<intent id>`)를 세지 않는다(kis_mock hk 8063과 같은 이유). 자금 라운드의 의도 저장은 계좌 잠금을 잡은 백엔드가 여전히 잠금을 가질 때만 커밋되며(`account_lock_lost`), 새 라운드는 잠금 직후 그 커밋을 기다린다. 게이트 활성화나 스케줄러 등록은 없다.

**v3 의도 — level plan 의 Binance Spot Demo 계좌 `binance_spot_demo` (hk 8793, 모의 전용)**:

`binance` 시장 레벨 플랜(USDT 현물, 항상 `mock_only`, venue `BINANCE`·세션 `crypto_24h`·계정 `demo`)의 한 버전 행이 E1 불변 v3 의도 하나가 된다. 🔴 모의 전용이다: 실계좌·게이트·`LOCKED_ENVELOPE`·킬 행은 바뀌지 않았고 이 계좌에는 킬 행도 live 스위치도 없다. 송신은 hk 8701 의 `SpotDemoOrderService` 하나뿐이며(두 번째 송신 구현 없음) `demo-api.binance.com` 외에는 닿지 않고 `BINANCE_SPOT_DEMO_ENABLED` 가 정확히 `"true"` 일 때만 열린다. 마이그레이션 `20261212_hk8793_binance_demo`(추가형: 계정·v3 shape CHECK 확장과 child 가드의 `not_sent` 사유 추가, downgrade 는 이 계좌의 의도가 있으면 거부, **운영자가 코드보다 먼저 적용**).

- **단위(USDT)**: 가격 열 `limit_price_krw`·`max_notional_krw`·`invalidation_price_krw` 는 이 계좌에서 **1e-8 USDT 정수**다(Toss 의 USD 센트가 선례). `0.662817 USDT` = `66_281_700`. 수량은 기초자산의 정확한 decimal 문자열(최대 소수 8자리, `quantity_decimal` 열)이다. 와이어에서는 모두 decimal 문자열이고(`usdt_to_e8`/`e8_to_usdt` 가 유일한 변환), 의도당 주문 상한은 hk 8701 의 `MAX_ORDER_NOTIONAL_USDT`(1,000 USDT)와 같은 값이며 테스트가 일치를 고정한다.
- **와이어(결정 A, fillwire 8794 와 합의)**: issue 응답 `intents[]` 항목은 `status`(`issued|existing|refused`)·`intent_id`·`journal_key`(`lps:<uuid>`)·`expires_at`·`limit_price_usdt`(decimal 문자열)·`order_price_usdt`(decimal|null; 기존 의도는 null)·`max_quantity`·`max_quantity_decimal`(같은 decimal 문자열)를 싣는다. issue 요청의 `quote` 는 `best_bid`·`bid_depth` decimal 문자열이다(기존 `QuoteBody`). child 본문은 `{action:"submit", intent_id, idempotency_key, quantity_decimal, limit_price_usdt}` 이며 `limit_price_usdt` 필드가 이 모양을 다른 계좌의 child 와 구분한다. 플랜 행의 trigger 는 `ask_at_or_below`(매수)·`bid_target_or_stop`(감축), 가격·`min_bid_depth` 는 decimal 문자열이다.
- **hk 8823 출시 범위(모델 C)**에 따라 E1 매수는 최신 활성 매수 플랜에서 발급·예약하며 LIMIT IOC로 송신한다. 발급은 계좌 지문별 잠금 아래 가용 USDT에서 기존 매수 예약을 뺀 금액으로 검사하고 플랜 가격에 PRICE_FILTER 격자를 적용한다. 매수 루트는 Spot Demo의 hk 8701 공용 선점 경로에서 커밋한다. 감축은 최신 활성 플랜의 `target` 또는 `stop` 발동으로 발급하며, 증명된 E1 루트에 결속된 LIMIT IOC로 송신한다. 감축 `pre_submit`은 `delivery_not_applicable`로 거부하며 루트 결속이 없는 감축 의도는 송신을 거부한다. 기존 Python 실행기는 자기 주문·포지션을 관리한다.
- **Binance Spot Demo 신규 진입 전환**은 두 프로세스가 같은 `.env.api`에서 읽는 `EXECUTION_INTENT_GATEWAY_BINANCE_DEMO_BUYS_ENABLED`로 제어한다. 기본 off에서는 E1 매수 발급·예약·송신을 `binance_demo_buys_disabled`로 거부하고 Python 실행기가 기존 방식으로 진입한다. 값이 정확히 `true`이면 E1이 매수를 담당하며 Python 실행기는 신규 매수용 planned 행과 claim을 만들지 않고 자기 주문의 대사와 청산을 계속한다. 두 경로는 각자의 송신 선점을 커밋한 뒤 상대 경로의 같은 종목 미해결 주문과 열린 포지션을 다시 확인한다. Python의 미송신 planned 행은 소유권을 만들지 않는다. Python 잔량은 거래소 수량 격자와 최소 명목 기준을 적용하며, 필터로 먼지를 입증할 수 없으면 E1 매수를 거부한다. 설계 세션이 공유 설정을 바꾸고 두 컨테이너를 함께 재시작한다.
- **E1 의도 권한**은 최신 실행 버전, 활성 배치, 전략 시장·단계, 만료, 매수 가격 상한과 감축 가격 하한, 주문별 승인을 포함한다. 배치가 같은 심볼·side·실행 버전을 재게시하면 기존 의도가 유효하다. 매수 발급은 플랜 수량을 수량 단위로 내린다. 감축 발급은 플랜의 호가 조건을 다시 평가하고 `min(플랜 수량, 확인한 free, Spot Demo 증명 잔량)`을 수량 단위로 내린다. KST 하루·실행 버전·다리마다 하나의 의도를 저장하며 의도 만료는 플랜 만료와 다음 KST 자정 중 이른 시각이다. 주문 시도 상한은 취소된 접수가 사용한 양을 계속 센다.
- **수명주기 소유권**: `SpotDemoOrderService`의 `submit_e1`이 E1의 계좌 지문·의도·child·결정적 `bdm-` ID·매수 루트에 송신을 바인딩한다. Spot Demo 상품·고정 demo 호스트·종목·방향 검증을 거쳐 원장 claim을 POST 전에 커밋한다. 같은 child 및 정규 주문이 이미 있으면 원장 결과를 읽는다. 다른 주문이나 확인 불가한 응답은 미해소로 남기며 재송신하지 않는다. hk 8701의 수동 원장 및 기존 전역 3개·종목 1개 규칙을 유지한다. 감축은 루트의 잔량을 사용한다. 열린 수동 루트가 있는 종목은 E1에서 `binance_demo_symbol_has_manual_root`로 거부한다.
- **수량과 종결**: Spot Demo 원장은 동일 계좌·심볼·루트에 속한 E1 child의 정산만 센다. 일치하는 주문 조회와 중복 제거한 완전한 `myTrades`가 입증한 체결에서 매수의 기초자산 수수료를 빼고 매도의 기초자산 수수료를 더한다. 미정산 주문은 예약을 유지한다. Binance Spot은 매도 수수료를 수취 통화 또는 BNB로 받는다. 기초자산이 BNB인 주문은 실제 기초자산 수수료 상한을 입증할 때까지 송신을 닫는다. 송신 직전 free 잔량을 다시 읽는다. 체결·취소·미접수 증거는 같은 정산을 거치며, 루트는 입증된 잔량이 0이거나 허용 수량·가격 범위 전체에서 거래소 최소 기준 미달을 증명하면 닫는다. dust의 정확한 수량과 증명에 사용한 필터를 원장에 남긴다. E1 매수 의도가 바인딩한 원래 플랜에서 검증한 목표가를 루트의 감축 주문가 상한으로 적용한다. 플랜 교체로 이 상한이 올라가지 않는다. 정산은 이 상한과 거래소 상한 중 낮은 값을 PRICE_FILTER 격자에서 내린 뒤 최소 명목을 검사하고 원래 플랜 ID와 적용 틱을 기록한다. 발급기는 발급할 다리의 지정가와 보호 하한에 PRICE_FILTER를 적용한다. 해당 다리의 플랜 지정가나 보호 하한이 격자 밖이면 `plan_price_off_exchange_grid`로 거부한다. 과거 진입 플랜의 천장은 감축 주문의 상한으로 쓰며 그 값의 격자 일치 여부만으로 기존 루트의 청산을 막지 않는다. 천장 자체의 격자 검사는 매수 발급 범위다. hk 8826·8822의 Binance 플랜 생산자는 원장 서비스의 E1 증명 잔량으로 감축 행을 만들고 공개 demo PRICE_FILTER·LOT_SIZE 격자를 적용한다(시장 데이터 계약의 「Binance Spot Demo 보유·격자」). 원래 플랜을 확인할 수 없으면 거래소 상한을 사용한다. 가격 상한을 입증하지 못한 팔 수 있는 수량은 루트에 유지한다. [Binance 수수료](https://developers.binance.com/en/docs/products/spot/faqs/commission_faq) · [Binance 필터](https://developers.binance.com/en/docs/products/spot/filters)
- **송신과 복구**: `EXECUTION_INTENT_GATEWAY_ENABLED` 및 `BINANCE_SPOT_DEMO_ENABLED`가 정확히 `"true"`이고 호출 확인을 받아야 한다. 전략 잠금 → Binance 게시 공유 잠금 → 플랜 심볼 잠금을 송신 시도까지 유지하므로 새 버전·빈 배치·전략 취소와 순서가 정해진다. 송신과 `-2013` 복구는 같은 원장 행을 잠근다. 복구는 현재 조회·최소 경과 시간·잘리지 않은 거래 목록으로 미접수를 입증하며, 복구가 먼저 원장을 닫으면 송신은 POST를 하지 않는다. 0 체결 접수는 검증한 주문 ID와 함께 취소를 기록한다. 구형 행의 중첩 취소 ID는 같은 ID를 브로커 조회가 증명한 후 채운다. `scripts/execution_intent_binance_demo_resolve.py`는 기본 preview이고 `--commit`에서만 기록한다. E1에는 확정 미송신·접수·미해소의 결과만 돌려주며 기존 `uncertain` 저널 행은 불변이다.
- **테스트**: `tests/services/execution_intent_gateway/test_binance_demo_core.py`(스키마·USDT 단위·결정표·마이그레이션 일치), `test_binance_demo_issuer.py`(item 1·3), `test_binance_demo_send.py`(item 2, 가짜 Binance transport 위의 실제 hk 8701 서비스), `test_binance_demo_gateway.py`(저널 선커밋·결과 기록·와이어), `test_binance_demo_resolver.py`, `test_binance_demo_db.py`(CI).

**v3 의도 — level plan 의 kis_live NXT 발급 (hk 8459, `decision/2026-12-05/at-8288-nxt-shared-journal` D7)**:

위 hk 8214 라우트와 발급기가 hk 8288 의 NXT 송신 경로에 의도를 공급한다. 게이트·`LOCKED_ENVELOPE`·P2 상수·공유 저널·forwarder 는 바뀌지 않았고 마이그레이션은 없다(hk 8219 CHECK 가 이미 NXT 형태를 받는다). 발급기는 아무것도 보내지 않는다.

- **범위**: `account_type='live'`·`market='kr_nxt'`·venue `NXT`·session `nxt_pre`|`nxt_after`인 **매수** 행만 `kis_live` 로 발급한다 — 의도 venue `nxt`, 결속 `market=kr_nxt`·`venue=NXT`·`session`. 매수 규칙(`ask_at_or_below` + `limit_at_plan`)과 기존 거부(전략 `live`(시장 `kr`), 계좌, 대체 버전, 이전 주문 정산, 현금, 상한)는 그대로다. `kis_mock` 은 `kr_nxt` 행을 계속 `market_not_supported` 로 거부하고 `kr_nxt` 감축 행도 `market_not_supported` 다(E1 은 자기 e1 진입만 팔 수 있다(D4). NXT 매도 발급은 이 범위에 없다).
- **만기**: `min(plan valid_until, 발급일(KST)의 그 NXT 세션 끝)` — `nxt_pre` 08:50, `nxt_after` 20:00(`kis_live_p2_evidence.session_deadlines`). 거래일 판정은 XKRX 달력(`krx_session_close` 의 상태)이다: 휴장·주말은 `session_closed`, 달력 미상은 `calendar_unknown`, 세션 끝 이후 요청은 `session_closed`. 세션 시작 전 발급은 허용한다. E1 의 24시간 상한 안이다.
- **보낼 수 없으면 저장·예약하지 않는다**: 기본 off NXT 송신 스위치 `EXECUTION_INTENT_GATEWAY_KIS_LIVE_NXT_ENABLED` 와 `KIS_LIVE_P2_NXT_ENABLED` 가 둘 다 정확히 `"true"` 가 아니면 `kis_live_nxt_disabled`, P2 공유 저널에 영구 `kill` 이벤트가 있으면 `pilot_killed`, 저널을 읽지 못하면 `pilot_envelope_refused`(`pilot_journal_unreadable`)로 거부한다 — 의도를 저장하지 않고 현금도 읽지 않는다. `SqlAlchemyGatewayStore.store_intent` 도 NXT 의도의 두 스위치를 insert 전후에 다시 읽는다. 스위치를 바꾸지 않는다.
- **저장 전 P2 봉투**: `check_p2_envelope` 가 송신 시점 claim 이 쓰는 `kis_live_p2_journal.check_envelope` 를 그대로 부른다 — claim 이 가능한 가장 이른 시각(`max(now, 세션 시작)`)에서 고정 10종목·종료일·매수 신규 주문 창(세션 끝 15분 전까지: 08:35, 19:45)을 판정하고, 그 시각 전에 의도가 만료되면 거부한다. NXT 적격은 P2 runner 규칙(`kr_symbol_universe` NXT 플래그가 적격·미정지·신선, `SqlLiveFacts.nxt_eligible`)이며 읽지 못하면 거부한다. 거부는 닫힌 코드 `pilot_envelope_refused`(`detail.reason`: 저널의 문장, `expires_before_order_window`, `nxt_ineligible`, `nxt_eligibility_unreadable`)이고 의도를 저장하지 않으며 현금도 읽지 않는다.
- **수량**: 정확히 `p2_order_quantity(지정가)` = max(1, floor(1,000,000원 / 지정가)) 주다. 계획 잔량(계획 수량 − 같은 lineage 의 체결)이 그보다 적거나 지정가가 P2 가격 상한 1,500,000원을 넘으면 `pilot_order_terms_refused` 다(올리지도 줄이지도 않는다).
- **멱등·대체**: 같은 날 같은 버전의 재요청은 저장된 의도를 돌려준다(컷오프 뒤에도; 송신은 저널이 다시 판정한다). `kis_live` NXT 의도의 대체 예약 해제는 게이트웨이와 같이 `kr_nxt` 버전을 읽는다.
- 🔴 **남은 틈**: ① 규칙 A 최종 체결 기록 CLI(`scripts.kis_live_final_fill`)는 venue `krx` 의도만 읽는다 — 접수된 NXT 주문은 종결 사실이 생기지 않아 같은 종목의 다음 NXT 발급이 `prior_intent_unsettled` 이고 그 현금도 계속 쥔다(fail-closed, 복구는 hk 8458 이후). ② E1 NXT 송신 직전 확인(`kis_live_nxt`)은 NXT 적격을 다시 읽지 않는다 — 의도는 발급일의 세션 끝에 만료된다. ③ 이전 주문 판정과 행 잠금의 정체성은 (계좌, 종목, venue)라 같은 종목의 KRX 정규장 SOR day order 는 NXT 발급에 보이지 않는다. 게이트를 켜기 전에 판단한다.
- **테스트**: `tests/services/execution_intent_gateway/test_level_plan_nxt_issuance.py`(발급·만기·세션 경계·휴장·달력 미상·봉투·적격·수량·이전 주문·대체 해제·발급 의도의 E1 forwarder claim), `test_level_plan_issuance_golden.py`(KRX·kis_mock 발급의 canonical JSON 과 digest, `5fa327c00` 에서 캡처).

**v3 의도 — level plan 발급 경로의 toss_live (hk 8354, 방향 `decision/2026-12-03/at-live-orders-by-approved-strategy`)**:

레벨 플랜 `us`(정규장) 행의 `account_type=live` 표지(위 시장 데이터 계약의 `mock_only` 절)는 이 발급 경로다.
계좌는 저장된 행의 시장이 정한다 — `account_type=live` 이고 `market='us'` 면 `toss_live`, 그 밖의 `live`
행은 `kis_live`(hk 8352), 나머지는 `kis_mock` 그대로다. 본문은 여전히 계좌·가격·수량을 이름 붙일 수 없다.
🔴 실계좌 주문 변경은 없다: 이 경로는 의도를 저장할 뿐이고, 브로커에 닿는 발급기의 행위는 자기 작업 중
`kis_mock` 주문의 취소 하나다(Toss 주문은 취소하지 않는다). 읽기 쪽은 계좌의 주문가능현금을 조회하는
`TossLiveCashReader`(읽기 전용 `GET /api/v1/buying-power`)와 정산 증거 조회뿐이며, 주문·정정·취소를 보내지
않는다.

- **형태**: `TossLiveLevelPlanIntentV3`(`account=toss_live`, `venue=us`, 결속 `market=us`·`venue=US`·
  `session=us_regular`). 🔴 `*_krw` 필드와 열은 KR 경로와 공유이고 **Toss 행에서는 단위가 USD 센트**다 —
  계획 가격(미국 달러)에 100 을 곱해 정수 센트로 만들고, 1센트보다 작은 틱(1달러 미만 종목의 소수 틱)은
  **반올림하지 않고 `price_not_whole_cent` 로 거부**한다. 수량은 정수 주이며 소수는 `quantity_not_whole` 이다.
  상한은 두 층이다. ① 공유 `LOCKED_ENVELOPE`·`MAX_INTENT_NOTIONAL_KRW`(5,000,000)이고 **이 계좌에서는 그 단위가
  센트**라서 의도당 상한이 USD 50,000 이다. ② hk 8217 stage-one 주문당 상한을 센트로 적용한다 — 의도 하나가
  인가할 수 있는 주문은 1,500 USD(150,000 센트)이고, 한 주문은 `floor(1,500 USD / 지정가)` 정수 주이며 지정가가
  1,500 USD 이하이면 최소 1주다(둘 다 `max_quantity × limit_price_krw ≤ 150,000` 하나에서 나온다). 넘는 계획은
  `stage_one_cap_exceeded` 로 거부하고 아무것도 저장하지 않는다. 같은 조건을 스키마
  (`TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS`)와 `ck_execution_intents_v3_shape` 의 Toss 분기가 반복한다.
- **세션·날짜**: 발급일은 **뉴욕 달력**의 날짜이고, 만료는 계획 만료와 **XNYS 정규장 마감**(조기 폐장 반영) 중
  이른 값이다(`us_session_close`). KRX 달력은 Toss 발급에 쓰지 않는다(발급기가 기본 KRX 창을 받더라도
  Toss 계좌는 XNYS 창으로 다시 판정한다).
- **전략**: 전략 id 는 `level_plan.<rules version>` 이고 레지스트리에서 **시장 `us`** 가 `live` 일 때만
  발급한다(`strategy_not_live`/`strategy_unavailable`). 저장 시점(`store_intent`)에 한 번 더 읽고, E1 Toss
  게이트 `EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED` 가 정확히 `true` 가 아니면 아무것도 저장하지 않고
  `toss_live_us_disabled` 로 답한다(200 `refused`, 503 아님). 매수만이며 감축(reduce) 행은 `side_not_supported` 다.
- **현금**: Toss `GET /api/v1/buying-power?currency=USD` 의 `cashBuyingPower` 를 **정수 센트**로 읽는다
  (`TossLiveCashReader`). 30초 신선도·없음·비유한·음수·1센트 미만은 0 이 아니라 unknown 이고,
  `cash_unknown` 으로 발급하지 않는다. 쥔 금액(이전 의도)·우선순위·엄격한 중단·계좌 잠금은 hk 8027 규칙 그대로다.
- 🔴 **이전 주문 정산은 Toss 주문 상세만 인정한다**: 같은 (계좌 참조, 종목, venue)의 이전 의도마다
  `review.toss_live_order_ledger` 의 terminal 주문 상세(`broker_status ∈ FILLED|CANCELED|REJECTED`,
  `filledQuantity` 판독 가능, `requires_manual_review` 아님, 로컬 상태 종결)가 그 주문 id 하나에 정확히
  하나이고, `execution_ledger_in_effect` 가 그 주문에 부킹한 수량(ROB-1379 supersede 적용, 정수)과 정확히
  같을 때만 정산이다. **ACK + 빈 원장은 0 이 아니다** — 아직 체결될 수 있는 주문이고 `prior_intent_unsettled`
  로 거부한다. 상세를 읽지 못하면 `prior_order_status_unknown`(settlement_unreadable)이다. 정산된 같은 lineage
  의 매수 체결은 새 수량에서 뺀다(음수·0 이면 `no_remaining_quantity`).
- 🔴 **커널의 신원 가드**: reconcile 커널은 가져온 상세의 `orderId` 가 그 원장 행의 브로커 주문번호와
  **정확히 같을 때만** 증거를 쓴다. 다르거나 비어 있으면(공백 포함) 종결로 쓰지 않고, rung 을 투영하지
  않으며, 체결을 부킹하지 않는다 — 아무것도 쓰지 않고 행을 열린 채 두어 다음 패스가 다시 조회한다.
  저장된 스냅샷의 `orderId` 도 정산 읽기에서 같은 대조를 통과해야 한다.
- **게이트웨이 쪽 판정도 같은 규칙**: `SqlPlanFacts.prior_unsettled` 가 Toss 의도에 대해 위 정산 읽기를 쓰고,
  `latest_change_seq` 는 `plan_venue='US'` 를 시장 `us` 로 읽어 superseded 판정을 KR 과 같게 한다.

**E1 게이트웨이 toss_live 전송 (hk 8463, 운영자 2026-12-05 "모의가 없는 미국 프리·애프터는 실전으로")**:
`get_intent_gateway` 가 `toss_live` 에 `TossLiveGatewayForwarder`
(`app/services/execution_intent_gateway/toss_live_gateway_forwarder.py`)를 등록하고, 계좌 kill 행
`toss_live_us`(hk 7119 시드 `GLOBAL_FREEZE`)를 `toss_live_kill_switch` 로 쓴다. 🔴 켜는 것은 모두 운영자 몫이다:
게이트 `EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED`(정확히 `true`), kill 행 `ACTIVE`, 레지스트리 전략 `live`(시장 `us`).
- **게이트웨이**: `decide(allow_live_toss=...)` 는 `toss_live`·v3·`level_plan_id` 의도만 live 로 받고, KIS 와 같은
  규칙(정정 `amend_unsupported_for_account`, 키 40자, 계정별 stage-one)을 적용한다. stage-one 은 정수 센트로
  `수량 × 지정가 ≤ 150,000`(1,500 USD, hk 8217). 게이트가 꺼져 있으면 `toss_live_us_disabled` 로 행 없이 거부하고,
  kill 저장소가 없으면 `submissions_killed`. KIS 게이트는 Toss 를 열지 않고 그 반대도 같다. 미전송 증명
  (`not_sent`)은 공용 사유 + `toss_live_us_disabled` 뿐이며 `kis_live_disabled` 는 Toss 자식을 미전송으로
  증명하지 못한다(hk 8354 자식 가드와 같다). Toss 제출은 plan guard 안에서 보내고, 호출자가 끊겨도 송신·기록이
  끝나도록 `track_live_task`+`shield` 로 돈다. 계획 가드의 예약 시점 레지스트리 확인도 Toss 는 시장 `us` 로 본다.
- **전송기**: 브로커 전에 게이트·venue(`us`/`US`)·stage-one·레지스트리 live·계좌 지문·kill·만료·세션을 보고,
  Toss 클라이언트가 POST 직전에 부르는 hook 에서 레지스트리 send lock(`prove_send_lock`)·level plan 버전 잠금
  (`level-plan:us:<심볼>`, 7464)·kill 행 잠금(`read_for_send(account="toss_live_us")`)·잠금 소유 증명을 다시 하고
  마지막에 게이트·계좌·세션 끝·만료를 동기로 본다. hook 은 HTTP 한 번만 허용한다(재시도 → `uncertain`).
  주문은 hk 8243 `ToolTossBroker`(preview→`_toss_place_order_impl`, 결정적 clientOrderId, 손실매도·경고·반대방향
  가드, accepted-only 원장)로만 나간다. `accepted` 는 orderId + clientOrderId echo + 원장 행이 있을 때만이고,
  원장 행이 없으면 orderId 를 남긴 `uncertain` 이다. 지정가는 센트/100 USD, 수량은 정수 주. 취소는 이 의도의
  accepted submit 주문번호만, 세션과 무관하게 한 번. 정정은 거부.
- **세션**: 기본은 XNYS 정규장만. `EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_SESSIONS` 가 `pre`·`post` 만으로 된
  쉼표 목록일 때만 그 세션을 **Toss 시장 달력의 pre/after 창 안에서** 연다. 다른 토큰(`day` 포함)이 하나라도
  있으면 전체 무효(정규장만). 달력을 못 읽으면 거부. 데이마켓은 열지 않는다. 발급기
  `toss_live_session_close` 는 `post` 가 목록에 있을 때만 Toss 의도 만료 상한을 정규장 종료 + 4시간(XNYS
  애프터 끝)으로 늘린다 — 실제 송신은 전송기의 Toss 달력 창이 다시 막는다. `pre` 는 같은 ET 날짜의 정규장
  종료 전이라 발급기 변경이 없다. 스키마·마이그레이션 변경 없음(plan session 은 `us_regular` 그대로).
- 테스트: `tests/services/execution_intent_gateway/test_live_toss_gateway.py`,
  `test_toss_live_gateway_forwarder.py`.

**v3 의도 — level plan 매수의 현금 예약과 예산 우선순위 (hk 8027, 방향 `decision/2026-12-02/sell-target-first` §6)**:

hk 8004 발급기를 매수에 그대로 쓰고 둘만 더한다. 계좌·게이트·상한·`LOCKED_ENVELOPE`·`MAX_INTENT_NOTIONAL_KRW`·실계좌 경로는 바뀌지 않았고 주문은 여전히 `kis_mock`/KRX 한 곳이다. 순수 규칙은 `app/services/execution_intent_gateway/level_plan_funding.py`(DB·브로커·시계 없음), 잠금·현금 읽기·기록은 `level_plan_funding_io.py`, 배선은 `level_plan_issuer.issue_level_plan_intents`(요청 여러 개)와 그 한 건짜리 `issue_level_plan_intent`다. 발급기는 이제 `funding`(현금 읽기·계좌 잠금·기록기) 인자가 **필수**다 — 현금 확인 없는 발급 경로가 기본값으로 남지 않게 한다.

- **예약은 의도 자체다.** 별도 예약 표가 없다. 계좌의 이전 매수 의도가 아직 쥔 금액은 읽을 때마다 E1 저널과 kis_mock 원장 증거에서 `held_notional` 로 도출한다: ① 아직 보내지 않은 몫 = 게이트웨이의 상한 산식(보낸 주문은 high-water 로 세고 취소가 풀지 않는다, D-4)으로 남은 수량 × 지정가, 의도 만료와 함께 소멸하고, **대체된 plan 버전(hk 8061)이면 즉시 0** 이다 — 같은 (market, symbol)의 저장된 최신 `plan_version` 이 의도의 것보다 크면 게이트웨이가 예약 시점과 전송 직전에 `plan_version_stale` 로 막으므로 그 의도는 다시 보낼 수 없다(판정은 게이트웨이와 같은 `latest_version`, 한 라운드에서 심볼마다 한 번 읽는다). 풀리는 것은 이 ① 뿐이다: 이미 보낸 주문(②)은 대체와 무관하게 원장이 종결을 증명할 때까지 쥔다. 시장을 정할 수 없는 venue·저장된 버전 없음·daily_plan 결속·level plan 결속이 아닌 의도는 풀지 않는다(모르면 쥔다); ② 종결이 증명되지 않은 주문 = 그 주문의 명목에서 실행 원장이 증명하는 체결(`reconciliation.filled_qty`, 주문이 하나일 때만) × 지정가를 뺀 값. 원장이 증명하는 **브로커 확인 취소·만료·정산**만 풀고(soft cancel 은 풀지 않는다), **체결은 소비**한다(부분 체결은 남은 수량만 쥔다). 증거가 주문을 놓지 못하는 의도(`sending`/`uncertain`, 원장 행 없음, 모호)는 전부 쥔 채로 둔다 — 모르는 상태가 현금을 풀지 않는다. 읽는 범위는 만료가 `now − 3일`(`RESERVATION_LOOKBACK`) 이후인 kis_mock 매수 의도 전부(스키마·심볼 무관: 모의 계좌는 하나)다.
- **현금은 읽고, 모르면 발급하지 않는다.** `KisMockCashReader` 가 `inquire-balance`(`is_mock=True` 고정)의 원본 행을 읽고 `parse_orderable_cash` 가 `stck_cash_ord_psbl_amt` → `ord_psbl_cash` 순으로 첫 존재 값을 정수 KRW 로 내린다(내림). 🔴 `KISClient.inquire_domestic_cash_balance` 요약의 `stck_cash_ord_psbl_amt` 는 필드가 비면 `0.0` 으로 채우므로 쓰지 않는다. 예수금(`dnca_tot_amt`)은 대기 매수가 쥔 현금을 무시하므로 대체값으로 쓰지 않는다. 값이 없거나 비었거나 음수·비유한·bool·파싱 불가이면 **0 이 아니라 unknown** 이고, 존재하는 필드가 잘못됐을 때 다음 필드로 넘어가지 않는다. 읽기가 30초(`CASH_MAX_AGE`)보다 오래돼도 unknown. unknown 은 `LevelPlanRefused("cash_unknown")` 이고 닫힌 사유 `cash_read_failed`·`cash_field_missing`·`cash_value_invalid`·`cash_stale` 가 `detail.reason` 이다(아무것도 저장하지 않는다, 한 주짜리 계획도 마찬가지).
- **모의 호스트의 주문가능현금이 이미 접수된 매수를 차감하는지는 검증하지 못했다 [unverified].** 그래서 쥔 금액은 항상 읽은 현금에서 한 번 더 뺀다. 브로커가 이미 차감한 접수 주문은 두 번 세어질 수 있고, 이는 과소 배정만 만들고 과대 배정은 만들지 않는다. 결정 기록이 읽은 현금과 쥔 금액을 둘 다 담아 이중 계산이 보인다.
- **우선순위.** 같은 요청 묶음의 계획은 먼저 `_prepare`(기존 발급기 검사 전부, 순서 그대로: 행·가격·한도·정책·버전·세션·이전 주문 상태)를 통과해야 후보가 된다 — 통과하지 못한 계획은 예산을 쓰지도 멈추게 하지도 않는다. 후보는 `scoring_rank`(점수 회차가 계획 `inputs` 에 쓴 값, 낮을수록 먼저; 순위 없는 계획은 모든 순위 계획 뒤) → `scoring_score` 내림차순 → `plan_id` 순으로 정렬되며(요청 순서·`plan_id` 만으로는 정해지지 않는다) 계좌 주문가능현금 − 쥔 금액 안에서 차례로 예약한다. 🔴 **엄격한 우선순위**: 처음으로 들어가지 않는 후보가 라운드를 멈추고, 그 뒤 후보는 더 작아서 들어가도 `not_funded` 다. 사유(닫힌 어휘): `insufficient_cash`(그 계획이 안 들어감), `behind_unfunded_higher_rank`(더 높은 순위가 안 들어가 라운드가 멈춤). 계획별 예산(hk 7464·워치리스트·`budget_below_one_share`)은 계획의 것이고 이 규칙이 바꾸지 않는다.
- **한 번에 한 라운드.** 계좌마다 PostgreSQL **세션 단위** advisory lock(`pg_try_advisory_lock`, 키 = `review.level_plan_funding:<account_ref>` 의 sha256 앞 8바이트 부호 있는 64비트)이 **라운드 전체**(후보 선별·현금 읽기·이전 의도 쥔 금액 읽기·의도 저장·결정 기록) 동안 유지되므로 두 프로세스가 같은 현금에서 배정하지 못한다. 🔴 트랜잭션 단위(`pg_try_advisory_xact_lock`)가 아니다(hk 8061): 그 형태는 라운드 내내 백엔드가 `idle in transaction` 이라 서버의 `idle_in_transaction_session_timeout` 이 라운드보다 짧으면 백엔드가 죽으면서 잠금이 조용히 풀리고 라운드는 계속 돌아 두 번째 프로세스가 같은 현금을 또 배정할 수 있었다. 지금은 전용 연결에서 잠금을 잡은 직후 커밋하고(세션 잠금은 커밋을 넘어 산다) 해제는 `callback_inbox.locks.PostgresJobAdvisoryLock`(풀리지 않았음이 증명되지 않으면 풀에 반납하지 않고 백엔드를 종료)을 그대로 쓰고, 프로세스가 죽으면 소켓이 닫혀 백엔드와 함께 잠금도 사라진다. 잠금은 기다리지 않고 **시도**한다(짧은 백오프 0.05→0.5초, 진 쪽은 연결을 돌려주고 쉰다): 기다리는 라운드가 풀 연결을 쥐고 있으면 잠금을 쥔 라운드가 끝내려고 필요로 하는 연결을 못 얻기 때문이다. 20초 안에 못 얻으면 그 계좌의 모든 요청이 `account_busy`(아무것도 읽거나 발급하지 않음, 다시 처리할 수 있다)로 거부된다. 🔴 `hold()` 가 돌려주는 `HeldLock.check()` 는 **각 의도를 저장하기 전에** 불린다: 같은 연결에서 `pg_backend_pid()` 를 읽어 잠금을 잡은 시점의 pid 와 같을 때만 통과한다(연결이 끊겨 SQLAlchemy 가 새 백엔드로 다시 붙으면 pid 가 달라지고 새 백엔드는 잠금이 없다). 통과하지 못하면(`AccountLockLost`) 그 라운드는 더 저장하지 않고 남은 요청은 `account_busy`(`detail.reason=lock_lost`)로 거부되며, 잠금을 잃은 뒤의 계획은 결정 기록 행도 만들지 않는다(닫힌 outcome/reason 어휘에 사실인 값이 없고, 기록 한 행의 CHECK 위반은 배치 전체를 잃게 한다). 이것은 브로커 펜싱이 아니다: 검사와 저장 사이의 좁은 틈은 남는다. 쓸 수 없는 계좌 참조는 잠금 없이 `account_unassigned` 로 거부된다. 현금은 라운드마다 한 번만, 그것도 후보가 있을 때만 읽는다.
- **중복 트리거는 의도 하나·예약 하나.** 의도 id 는 (market, symbol, plan_version, 발급일)의 함수이므로 같은 트리거(같은 묶음 안의 중복, 재전달, 같은 버전을 재진술한 행)는 저장된 의도를 그대로 돌려주고(`created=False`) 현금을 읽거나 다시 예약하지 않는다.
- **결정 기록 (`review.level_plan_funding_decisions`, 마이그레이션 `20261202_hk8027_plan_funding`).** 현금에 닿은 계획마다 한 행(`funded`·`not_funded`·`cash_unknown`, 닫힌 사유, 요청 금액, 읽은 현금·시각, 쥔 금액, 배정 가능액, 순위·점수, 의도 id)을 추가한다. 추가 전용(UPDATE·DELETE·TRUNCATE 는 모든 역할에 거부), `at_app` 은 조건부 SELECT·INSERT, downgrade 는 행이 있으면 거부, CHECK 가 결과별로 가질 수 있는 값만 허용한다(`cash_unknown` 은 숫자를 갖지 않는다). 🔴 이 기록은 증거이지 권한이 아니다: 쓰기 실패·표 없음은 경고 로그만 남기고 이미 저장된 의도를 되돌리지 않는다. 마이그레이션은 `20261202_hk8035_kr_program` 위의 평범한 리비전이다(merge 리비전이 아님).
- **드라이 재생**: `--cash-krw`(기본 100,000,000)와 이벤트 `trigger_batch`(`plan_ids`)·`cash`(`krw`)가 더해졌다.
- **읽기 전용 점검 (hk 8061)**: `uv run python -m scripts.level_plan_reservation_check --state before_submit|after_accept|after_partial_fill|after_cancel [--previous 앞 단계 파일] [--out 새 파일]` (`DATABASE_URL` 은 읽기용 DSN) — 모의 계좌의 `inquire-balance` 주문가능현금(읽기)과 로컬 예약 합계(`reserved_for_account`, 의도마다 `unsent_krw + open_krw` 로 쪼갠 쥔 금액·superseded 여부)와 `available = 현금 − 예약` 을 한 장으로 찍고, `--previous` 가 있으면 현금·예약·available 의 변화와 `broker_cash_dropped|unchanged|rose` 를 함께 낸다. 같은 주문이 unsent 와 open 에 동시에 들어가지 않음은 한 의도의 쥔 금액 = unsent + open ≤ 명목으로 고정된다. 잠금·의도 저장·결정 기록·주문은 없다(READ ONLY 읽기와 잔고 읽기뿐, 정적 테스트가 이를 확인). 🔴 이것은 **측정**이지 규칙 변경이 아니다: 모의 호스트의 주문가능현금이 접수된 매수를 이미 차감하는지는 여전히 검증되지 않았고, 예약은 그래도 한 번 더 뺀다. `--out` 은 기존 파일을 덮어쓰지 않고, 현금을 읽지 못하면(0 이 아니다) 종료 코드 1 이며 예약은 그대로 출력된다.
- **테스트**: `tests/services/execution_intent_gateway/test_level_plan_funding.py`(우선순위·엄격한 중단·검사 통과분만 후보·취소 해제·체결 소비·부분 체결·모르는 상태 유지·unknown 현금·중복 트리거·잠금·기록기 실패, 규칙마다 변이 시험으로 확인), `tests/test_hk8027_level_plan_funding_migration.py`(단일 head·CHECK 를 SQLite 로 평가), `test_level_plan_funding_db.py`(CI: SQL 읽기·잠금·기록·추가 전용).

**v3 의도 — level plan 감축(reduce) 행의 매도 의도 (hk 8063, 방향 `decision/2026-12-02/sell-target-first`)**:

hk 8004 발급기가 `reduce` 행도 받는다. 범위는 같다: `kis_mock`/KRX/`krx_regular` 한 곳, 실계좌 없음, E1 게이트·`LOCKED_ENVELOPE`·`MAX_INTENT_NOTIONAL_KRW`·손실매도 가드(하드룰 4)는 바뀌지 않았다 — 손절 다리는 하위 `place_order` 경로의 기존 가드가 그대로 본다. 발급기는 여전히 아무것도 보내지 않고(취소만 예외), 매수 경로의 출력·digest·id 는 바이트 동일하다(`LevelPlanBinding`·`LevelPlanIntentV3` 는 건드리지 않았다).

- **구성**: `level_plan_issuer.py` 의 `check_reduce_row`·`decide_order_price`·`build_reduce_intent`·`reduce_intent_id`, 스키마 `LevelPlanReduceBinding`/`LevelPlanReduceIntentV3`(별도 클래스: 매수 digest 불변), `plan_binding.snapshot_of_level_plan_reduce`, 마이그레이션 `20261202_hk8063_reduce_intent`(추가형: `level_plan_leg`·`level_plan_delivery` 열, v3 shape CHECK 의 level plan 가지를 buy 또는 reduce 로, "v3 only" CHECK 에 두 열 포함; 저널 가드·그랜트 변경 없음; downgrade 는 reduce 의도가 있으면 거부; **운영자가 적용**한다 — 코드보다 먼저).
- **hold·watch 행은 아무것도 발급하지 않는다**: 활성(`active`) 감축 행만 받는다. hold(`long_horizon_hold`)·watch 행은 `row_not_active`(저장 0, 증거 읽기 0, 현금 읽기 0).
- **다리마다 의도 하나**: 감축 행은 익절(`target`)과 손절(`stop`) 두 다리이고 둘은 동시에 살아 있을 수 없다. 한 의도 안의 두 번째 주문은 같은 캡에 합산되고 취소해도 풀리지 않으므로(D-4) 다리마다 별도 의도로 발급한다: `reduce_intent_id(market, symbol, plan_version, KST 발급일, leg)`. 둘 다 같은 scoring run·batch·plan row·plan version 에 결속된다. 의도의 `limit_price_krw` 는 그 다리의 가격 하한(익절: 목표, 손절: 행의 `price_lower` = `ceil_tick(stop × (1 − slippage))` 보호 하한), `max_slippage_bps` 는 0, `max_notional_krw` 는 `수량 × 그 다리의 최고 가격`(익절: 목표, 손절: 손절가)이라 하한 아래 가격은 `price_outside_bound`, 상한 위 가격은 `notional_cap_exceeded` 로 게이트웨이가 거부한다. inventory 는 정확히 `[보유 − 수량, 보유]` 이다(스키마·DB CHECK 가 반복).
- **수량 = 브로커가 증명한 매도 가능 수량**: 요청이 `position`(브로커 확인 보유)과 `sellable`(보유에서 열린 매도 주문 전부를 뺀 값)을 싣는다. 의도 수량 = `min(행의 계획 수량 − 같은 plan version 의 매도 체결, sellable)`, 어떤 경우에도 보유·계획을 넘지 않는다. 🔴 감축 행의 계획 수량은 그 빌드의 보유에서 이미 빠져 있어서(보유 − 예약) 부분 체결 뒤의 재계획은 줄어든 보유에서 다시 계산하므로, 앞선 *버전*의 체결은 다시 빼지 않는다 — 두 번 빼면 그 버전의 일부 주식이 손절 없이 남고 의도 id(버전·날짜·다리)는 채울 수 없다(매수는 재계획이 예산을 되살리므로 배치 날짜 기준 그대로). `sellable` 이 없거나 정수가 아니거나 음수이거나 보유보다 크면 `sellable_unproven`, 0 이면 `no_remaining_quantity`. 같은 lineage 판정은 같은 쪽(side)의 체결만 센다(`assess_prior(side=…)`): 매수 체결은 이미 보유에 들어 있고 매도 체결은 이미 보유에서 빠졌다. 매도는 현금이 필요 없으므로 펀딩 라운드에 들어가지 않는다(현금 읽기 0, 계좌 잠금 아래 저장).
- **라우트의 생략 수량 증명 (hk 8426)**: `kis_mock` 감축 의도를 새로 발급할 때 요청에 빠진 `position`은 완주한 KIS 모의 잔고로 증명한다. 빠진 `sellable`은 보유에서 모의 원장의 열린 매도 잔량, 전송 중이거나 결과가 불명인 E1 매도 요청, 보호수량을 뺀다. 판독 실패나 불완전한 증거는 `position_unproven` 또는 `sellable_unproven`으로, 보호수량이 보유를 넘으면 `protected_exceeds_position`으로 거부한다. 잔고 조회 전후에 예약의 식별자와 수량을 대조하고 달라지면 `sellable_unproven`이다. 이전 KST 날짜의 모의 DAY 주문과 전송되지 않았음이 확인된 정정은 예약에서 제외하고, 같은 주문의 원장과 E1 예약은 한 번만 센다. 열린 주문의 누적 체결이 null이면 전체 주문 수량을 예약하며, 체결 상태에서는 누적 체결 증거 또는 전량 체결 표지가 필요하다. 기존 모의 보호수량 정책은 0을 반환하며 실계좌 보호 설정을 조회하지 않는다. 모의 보호 설정 저장은 범위 밖이다. 명시한 수량은 그대로 사용하고 같은 날 이미 발급한 의도는 수량을 다시 읽지 않고 반환한다.
- **delivery 모드는 버전당 하나**: `pre_submit`(세션이 열린 뒤 익절 지정가를 미리 걸어 둔다 — `session_open` 이전은 `session_not_open`) 또는 `trigger`(Fillwire 가 최우선 매수호가가 목표에 닿고 호가 잔량이 충분할 때 보낸다). 모드는 의도에 저장된다(`level_plan_delivery`). 같은 버전의 다른 의도(다른 다리·다른 날)나 같은 의도가 다른 모드로 저장돼 있으면 반대 모드 요청은 `delivery_mode_conflict`(취소·상태 읽기 전에 거부). 모드가 없으면 `delivery_mode_required`, 다리가 없으면 `leg_required`, 매수 행에 이 필드를 주면 `delivery_not_applicable`. 손절은 두 모드 모두 trigger 다(호가가 손절가 이하); 의도는 그 버전의 모드를 기록한다.
- **trigger 는 발급기가 다시 평가한다**: `pre_submit` 익절을 뺀 모든 다리는 요청에 `quote`(발화시킨 호가)가 필요하다(`trigger_required`). 발급기는 plan 자신의 규칙 `trigger_rules.evaluate`(세션·venue·5초 신선도 포함)로 그 호가가 **이 다리**를 발화시키는지 다시 판정하고(`trigger_not_fired`, 사유는 `detail.reason`), 주문 가격은 그 결과(최우선 매수호가를 `[floor, target]` 으로 자른 값 — 보호 하한 아래로는 절대 내려가지 않는다)다. 새 의도를 만들 때만 평가한다: 이미 있는 의도(중복·재연결 트리거)는 저장된 대로 돌려주고 같은 journal key(`lps:<intent_id>`)로 재생된다. 같은 키에 다른 가격은 게이트웨이의 `conflict` 다(두 번째 주문 아님).
- **두 번째 다리는 첫 번째가 작업 중이면 보내지지 않는다**: 발급기는 같은 심볼의 이전 의도의 주문을 먼저 읽고(상태 읽기 → 취소 순서, 모르면 `prior_order_status_unknown`), 우리 것이면서 원장이 취소 가능함을 증명한 작업 중 주문 하나만 결정적 키로 취소하고 `prior_order_working` 으로 거부한다. 저널의 "cancel accepted" 는 정산이 아니다 — 원장이 확인된 취소(`broker_cancel_confirmed`)를 보일 때까지 `prior_intent_unsettled`. 정산된 뒤에야 손절이 발급되고 수량은 `계획 − 같은 plan version 의 체결된 매도` 로 줄어든다. 🔴 발급기는 취소를 요청하고 거부할 뿐 손절까지 이어서 내지 않는다: 호출자(Fillwire)가 원장 정산을 확인한 뒤 같은 다리를 다시 요청해야 하고(현재 `position`·`sellable`, 그리고 새로 조건을 만족하는 호가 `quote` 와 함께), 그러지 않으면 취소 뒤 포지션이 손절 없이 남는다. 발급기를 우회해도 게이트웨이의 기존 `prior_intent_unsettled` 규칙이 같은 (계좌, 심볼, venue) 의 정산되지 않은 주문 옆의 submit 을 예약 시점과 전송 직전에 거부한다.
- **superseded 는 발급하지 않는다**: 같은 (market, symbol)에 더 높은 `plan_version` 이 있으면 `plan_version_stale`(저장 0, 증거 읽기 0). 이미 발급된 의도는 게이트웨이가 예약·전송 직전에 같은 규칙으로 거부한다.
- **행 검사 `reduce_bounds_invalid`**: 행의 `trigger_params`(target·stop·depth·session·venue·quote age)·`sell_target_price`·`stop_price`·`price_params`(stop·`max_slippage_bps`)가 서로 일치해야 하고, 보호 하한이 선언된 슬리피지보다 느슨하면 거부한다. 가격 순서 `floor ≤ stop < target` 아니면 `price_zone_invalid`.
- **드라이 재생**: `scripts/level_plan_intent_replay` 가 감축 행을 재생한다 — `trigger` 이벤트에 `delivery`·`leg`·`quote`(·`position`·`sellable`), `settle` 이벤트에 `leg` 가 더해졌고, 기본 이벤트는 `pre_submit` 익절 중복·재연결(주문 1건) 뒤 같은 버전의 `trigger` 모드 요청(`delivery_mode_conflict`)이다. `--expect-sends` 는 그대로 `place` 건수를 센다. 감축 예시는 `contracts/level-plans/v2/examples/reduce_short_kr.yaml`.
- **알려진 한계**: 의도 id 에 날짜가 들어가므로 며칠에 걸친 버전은 날마다 새 의도(같은 모드)이고, 전날의 작업 중 주문은 위 취소·정산 절차를 거친다. 이 PR 은 Fillwire 쪽 배선(hk 7465)을 포함하지 않는다.
- **테스트**: `tests/services/execution_intent_gateway/test_level_plan_reduce.py`(규칙마다), `test_level_plan_replay.py`(재생·`--expect-sends`), `test_level_plan_migration.py`(CHECK 를 SQLite 로 평가), `test_level_plan_intent_db.py`(CI: SQL 읽기·CHECK·왕복).

**자율 주문 결정 모듈 (hk 7118, 6939 N3)**: `app/services/execution_intent_gateway/autonomous_decisions.py` 는 6939 §2 셀 표와 §3 I1·I1a·I1b·I2·I7–I11·I14 를 한 곳에 모은 **순수 함수**다(표준 라이브러리만 import, DB·브로커·네트워크·env·시계 없음 — `now` 는 입력). 🔴 아직 `decide*`·forwarder 어디에도 연결되지 않았고(N4/N6/N10+), 기존 `decisions.py`·`upbit_decisions.py` 동작은 그대로다. 잠금 상수 `LOCKED_LIMITS`(건당 2,000,000 KRW·`live_half` 1,000,000 KRW·`ONE_SHARE_CEILING_KRW` 10,000,000 KRW(수량 정확히 1, 1주가 적용 상한 초과일 때만)·계좌당 작업 주문 4건·호가 신선도 5초)는 env·CLI·정책으로 바꿀 수 없고 테스트가 독립 리터럴로 고정한다. US 금액은 intent 에 발행 시 저장된 FX 스냅샷으로 KRW 환산하며 없으면 `fx_snapshot_missing`(대체 환율 없음). 스프레드 게이트는 정책 키 `autonomous_orders.spread_gate_bp.{regular,extended,upbit}` 이며 이 PR 은 `trading_policy.yaml` 을 고치지 않으므로 키가 없는 동안 `spread_limit_unavailable` 로 거부한다. 정책 키는 `TradingPolicyDocument.autonomous_orders`(선택, 유한 양수만)로 스키마에 있다. KIS US pre/post·Toss US 데이마켓은 `cell_unsupported`, Toss US pre/post 는 `toss_live_us_sessions` 가 그 세션을 나열할 때만 열리고 정수 수량 지정가·금액 주문 없음만 허용한다. 시장가 주문은 어느 셀에서도 받지 않는다(브로커가 가격 상한을 강제하지 않아 상한이 지켜지지 않는다). 1주 예외는 주식 셀에만 적용되고 Upbit 에는 없다. 매도는 같은 intent lineage 의 작업 중·불명 매도 수량을 더해 그 lineage 의 확인 수량과 비교한다. 매수는 승인 수량·KRW 금액에서 D-4 계수 노출(보낸 모든 주문의 주문별 high-water, 확정 취소도 풀지 않음)을 뺀 잔여를 수량과 금액 둘 다로 검사하고, 정정은 대상 주문의 예약 수량·금액을 되돌려 계산한다. 자율 경로의 Toss KR·US 주문은 모든 세션에서 정수 수량 지정가만 받는다(설계 6939 §2, ESC 703702). 금액(`orderAmount`) 주문은 브로커가 수량을 정해 intent `max_quantity`·포지션 한도를 증명할 수 없으므로 닫힌 코드 `order_form_not_accepted` 로 거부하고, 소수 수량도 같은 코드로 거부한다. 수동 Toss 경로는 바뀌지 않는다. 모르는 입력은 전부 거부(fail closed)이고 cancel 은 이 모듈에서 항상 허용이다. 테스트 `tests/services/execution_intent_gateway/test_autonomous_decisions.py`.

**승인 전략의 KIS live KR (hk 8219)**: `kis_live` forwarder는 v3 레벨 플랜 intent의 `strategy` 문자열과 정확히 일치하는 registry 항목이 child 예약·실제 전송 직전에 `live`이고 시장 `kr`을 포함해야 한다. 전송 시 registry 잠금을 해당 경계까지 유지한다. live 레벨 플랜 intent의 발급과 live 조회·최종 체결 증거 기록은 hk 8274 후속 범위이며 이 PR은 그 경로를 제공하지 않는다. 그 전까지 live 주문은 `filled`, 취소, 만료를 포함해 플랜 가드에서 모두 미종결이다. `EXECUTION_INTENT_GATEWAY_KIS_LIVE_ENABLED`는 정확히 `"true"`만 켜지고 기본 off다. 기존 E1 게이트·호출별 confirm, `kis_live_kr` kill 행 `ACTIVE`, 실제 요청 계좌의 지문, 기존 주문 가격·손실매도 가드는 그대로 필요하다. 취소는 전략 상태·kill·만료를 검사하지 않으며 같은 계좌 지문과 E1 저널 대상 결속을 확인한다.

KRX 신규 송신 경계는 registry 잠금 → `level-plan:kr:<symbol>` 게시자 잠금 → `kis_live_kr` 행 `FOR SHARE` 순서로 같은 트랜잭션에서 잡는다. 게시자 잠금 아래 최신 플랜 버전을 다시 읽고, 두 advisory 잠금과 최초 백엔드의 소유를 마지막 DB 조회로 확인한다. 이후 동기적으로 정규장과 intent 만료를 재검사하고, 첫 HTTP 시도가 응답 또는 예외로 끝나는 즉시 잠금을 해제한다. 먼저 커밋된 동결·상위 버전은 송신을 막고, 송신이 잠금을 먼저 잡으면 동결·새 플랜 저장은 잠금 해제까지 기다린다. 잠금을 확인한 뒤 DB 백엔드가 죽는 경우까지 HTTP와 원자적으로 묶는 브로커 fencing은 없다. 이 추가 게시자 잠금은 KIS live에만 적용하며 위 kis_mock 경로의 경합 설명은 그대로다.

계획 행 잠금을 잡기 전부터 전송 완료의 단조 시계 기한은 60초이며 미리보기가 지연돼도 이 기한 이후에는 송신하지 않는다. 마지막 전송 검사와 HTTP 응답 본문 수신에는 합계 10초를 추가 상한으로 둔다. 송신 경계 전 기한·요청 취소·종료는 송신 권한을 동기적으로 철회하고 미전송을 기록한다. 서버 종료 신호를 받으면 요청과 lifespan drain을 기다리기 전에 게이트웨이 전체를 종료 중으로 표시해 아직 송신 경계를 넘지 않은 live 요청을 모두 막고, 이미 경계를 넘은 요청만 결과 기록을 계속한다. 계획 잠금 획득 자체가 실패한 경우도 브로커에 도달하지 않았으므로 `strategy_unavailable` 미전송이다. 송신 뒤 아직 실행 중이고 ACK가 없으면 `sending`을 유지하며, 작업이 끝났으나 결과가 불명확할 때 `uncertain`으로 기록한다. 어느 경우든 같은 키를 재전송하지 않는다. 전송 경계 잠금 트랜잭션은 기존에 더 짧은 제한을 완화하지 않는 범위에서 statement 15초·idle 30초 제한을, 바깥 계획 행 잠금 트랜잭션은 statement 15초·idle 75초 제한을 적용한다. 기존 idle 또는 transaction 제한이 각각의 기한보다 짧아 안전한 잠금 유지가 불가능하면 송신을 거부한다. 응답 후 연결 정리도 제한 시간을 두고 실패 시 연결 무효화를 시도한다. 프로세스가 멈추거나 DB가 종료되는 경우까지 브로커와 DB의 원자성은 보장하지 않는다.

각 KIS live submit은 하나의 소유 작업만 E1 결과를 기록한다. 중복 JSON 키가 없고 2xx·`rt_cd="0"`이며 주문번호들이 서로 일치하는 응답만 ACK다. 응답을 보관한 뒤 전송 경계 연결 정리를 먼저 시작하고, 정리가 제한 시간을 넘어도 ACK 검증과 E1 기록을 진행한다. 정리 작업이 취소를 삼키면 추적은 유지하지만 DB 잠금의 즉시 해제는 보장되지 않으며 연결 상태와 DB의 제한 시간에 달려 있다. ACK와 지점번호를 먼저 E1 `accepted`로 커밋한 뒤 기존 live 원장·Redis 등 후속 작업을 진행한다. 요청이 취소돼도 이미 송신한 소유 작업은 계속 결과를 기록하며, 후속 정리에는 시간 제한을 두고 실패를 기록한다. 취소 ACK도 중복 JSON 키가 없는 성공 응답이어야 하며, E1 취소 ACK는 지연 삽입을 포함해 live 원장을 취소·종결 처리하지 않는다. 기존 KIS 공통 대사는 E1 원장을 별도 보류하지 않으며 이 PR에서 변경하지 않는다. 누적 스냅샷 부기·부분 체결 후 취소 종결과 FIFO 연계는 hk 8322에서 해결한다. 이 PR은 hk 8322 병합 전까지 보류하며 live 게이트는 기본 off다. DB 기록이 계속 불가능한 상태에서 프로세스가 강제 종료되면 메모리에만 있던 응답은 보존할 수 없다. KIS 응답의 `KRX_FWDG_ORD_ORGNO`와 주문 조회의 `ord_gno_brno`가 실제 P2 응답에서 같은 지점번호인지의 실계좌 확인은 이 변경에서 수행하지 않았다.

KRX 정규장은 기존 국내 주문 경로로 보내며 선택된 KRX/SOR 경로를 저널 결과에 남긴다. NXT 적격 종목의 SOR day order는 기존 계약대로 KRX 마감 후 NXT 세션에서도 체결될 수 있다. E1 forwarder는 NXT 취소·정정을 `venue_unavailable`로 송신 전에 거부한다(hk 8458까지).

**E1 NXT 신규 주문 — P2 공유 저널 (hk 8288, `decision/2026-12-05/at-8288-nxt-shared-journal` D2·D4·D6)**: plan venue `NXT`·세션 `nxt_pre`|`nxt_after`인 kis_live v3 의도의 submit은 `app/services/execution_intent_gateway/kis_live_nxt.py`가 처리한다. 새 전송 경로는 없다: 기존 P2 어댑터 `kis_live_p2_adapter.submit`(유일한 `PilotDispatch`)만 쓰고, 그 송신 직전 훅에서 `PilotJournal.claim`을 origin `e1`로 쓴다. 그래서 주문 하나·포지션 하나·일 20건·일 손실·kill·전역 kill·계좌 결속·고정 종목·종료일·컷오프·가격 상한·`p2_order_quantity`를 P2 runner와 같은 advisory lock 아래 공유한다(먼저 claim한 쪽이 쓴다). P2 signal id는 E1 child 키의 결정적 함수(`e1-` + sha256 앞 32자)이고 child 결과의 `p2_signal_id`에 남는다. 게이트: 기존 kis_live 게이트 AND 기본 off `EXECUTION_INTENT_GATEWAY_KIS_LIVE_NXT_ENABLED`(정확히 `"true"`) AND `KIS_LIVE_P2_NXT_ENABLED`, 그리고 레지스트리 `live`·계좌 kill 행 `ACTIVE`·계좌 지문·만기·세션을 예약 시점과 송신 직전(claim 직전)에 다시 읽는다. 송신 직전 확인은 KRX edge와 같이 한 트랜잭션에서 레지스트리 send lock, `level-plan:kr_nxt:<symbol>` 게시자 잠금과 플랜 버전 재확인, `kis_live_kr` kill 행 FOR SHARE를 잡고 HTTP 시도가 끝날 때까지 유지한다. claim 후 송신 전에 취소되면 attempt를 revoke해 미전송이 증명될 때 저널에 `rejected`, 아니면 `unresolved`를 남긴다. 매도 진입은 체결된 매도만 닫는다(저널 admission과 같은 규칙). claim 전의 모든 거부와 claim 거부(`PilotJournalBlocked.code`)는 브로커 호출 없이 닫힌 사유로 child를 `not_sent`로 끝낸다: `kis_live_nxt_disabled`·`pilot_killed`·`pilot_order_pending`·`pilot_daily_order_limit`·`pilot_daily_loss_limit`·`pilot_global_kill`·`pilot_account_binding`·`pilot_position_open`·`pilot_envelope_refused`·`pilot_order_terms_refused`·`pilot_sell_entry_mismatch`(마이그레이션 `20261205_hk8288_kis_live_nxt`가 kis_live child guard 목록에 더한다). 같은 signal의 중복 claim은 첫 송신이 있었을 수 있으므로 `not_sent`가 아니라 불명이다. `accepted`는 브로커가 주문번호와 지점번호를 주고 저널 ACK가 기록됐을 때만이고, 그 밖의 claim 이후 결과는 불명(`unresolved` 이벤트)이며 재송신하지 않는다(복구는 hk 8458). 매도는 같은 전략·같은 종목의 e1 origin 열린 진입 하나(`entry_signal_id`, claim payload의 `strategy`를 저널 admission이 대조)만 팔고, 기존 보유분 NXT 매도는 `pilot_sell_entry_mismatch`로 거부한다. 게이트를 켜는 것은 origin을 아는 러너 이미지가 롤백 대상이 된 뒤의 별도 결정이다(D6). 건별 상한은 1,000,000원이며 주당 1,500,000원 이하의 1주는 허용한다. registry 예산은 아직 상한에 읽지 않는다. 실전 Toss US와 US 레벨 플랜은 이 범위에 포함되지 않으며 US 주간거래는 기존 KIS P6에 남는다. 예약 저널을 먼저 커밋하고 송신 여부가 불명확한 키는 재송신하지 않는다.

**toss_live 미국 정규장 forwarder (hk 8243)**: `app/services/execution_intent_gateway/toss_live_us_forwarder.py`의 `TossLiveUsForwarder`는 `toss_live`·`equity_us` 주문을 XNYS 정규장(`us_market_session == "regular"`, 조기 폐장 반영)에서만 보낸다. 게이트는 기본 off `EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED`(정확히 `"true"`)와 호출별 `confirm=True`이며, 둘 중 하나라도 없으면 claim·브로커 호출이 없다. 프리·애프터·데이마켓·휴장(`session_unsupported`), 시장가(`market_order_unsupported`), 금액 주문(`notional_unsupported`), 소수·0 수량(`fractional_unsupported`)은 claim 전에 거부하고 정정은 `amend_unsupported`다. 🔴 claim 행은 브로커 호출 전에 journal(`ClaimJournal` 프로토콜)에 커밋되고 claim 하나에 송신 하나다 — pre-send hook 은 두 번째 HTTP 시도를 거부하고 게이트·stopping·세션·만료를 송신 직전에 다시 본다. 같은 키는 첫 답을 재생하고 내용이 다르면 `conflict`다. `accepted` 는 Toss `orderId` 와 claim 의 clientOrderId echo 가 일치할 때만이고, 그 밖(echo 없음·불일치·재시도된 송신·판독 불가·예외)은 `uncertain` 으로 남아 재송신하지 않으며 `resolve` 가 같은 종목·방향·수량·지정가의 clientOrderId 주문이 정확히 하나일 때만 묶는다. Toss 가 400·401·403·404·422 로 거절했고 시도가 하나였을 때만 `broker_rejected`(미생성 증명)다. 주문은 기존 `toss_preview_order`(approval_hash)→`_toss_place_order_impl`(결정적 clientOrderId) 경로로만 나가므로 손실매도·경고·반대방향 대기 가드가 그대로 적용되고, hook 이 불리기 전의 가드 거부는 `not_sent`다. 원장은 `record_toss_place_order`(accepted-only)로만 쓰고 체결은 `toss_reconcile` 몫이다. 취소는 이 forwarder 가 accepted 로 기록한 자기 submit 의 주문번호만이다. `begin_shutdown` 뒤에는 send edge 에 닿지 않은 submit 을 보내지 않는다. 의도 스키마·발급은 hk 8354, 게이트웨이 배선은 hk 8463(`TossLiveGatewayForwarder` 가 이 모듈의 `ToolTossBroker`·`classify_submit` 을 쓴다)이다. 테스트 `tests/services/execution_intent_gateway/test_toss_live_us_forwarder.py`.

**upbit_live 계좌 (hk 5441, 설계 `docs/design/5438-go-execution-path.md` §2~§4·§8.2, 운영자 결정 `decision/2026-11-20/at-5438-d1-d19`)**:

   hk 5441의 명시 운영자 결정(2026-11-20, `decision/2026-11-20/at-5438-d1-d19` D3)은 의도 게이트웨이의 `upbit_live` v2 위임장 경로를 허용한다 — `EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED`(기본 false) AND 위임장 AND 계좌 kill 행 `ACTIVE` AND 호출별 confirm 헤더가 모두 필요하다. hk 8500의 v3 레벨 플랜 경로는 위 표의 승인된 전략이 권한이며 두 경로의 기존 게이트·`LOCKED_ENVELOPE`·손실매도 가드·쿨다운·loss_cut 상수는 바뀌지 않는다.

실계좌다. v2 위임장 경로는 D3 조건을, 승인 전략의 v3 레벨 플랜 경로는 위 hk 8500 조건을 따른다. 이 절은 무엇이 주문을 막는지의 정본이고, 세부 wire 는 `docs/design/1440-intent-gateway-contract.md` 의 "upbit_live" 절이다.

**Upbit 수동 주문 조건 확인 (hk 6789)**: `scripts/upbit_order_check.py`는 signed `GET /v1/orders/chance`와 로컬 호가 단위·최소 금액·잔고 검사를 제공한다. `--confirm-test`와 정확히 `UPBIT_ORDER_TEST_ENABLED=true`가 모두 있을 때만 `POST /v1/orders/test`를 호출한다. 이 검증 endpoint는 입력 주문을 검증하지만 주문을 생성하지 않으며, 통과는 주문 수락이나 체결을 뜻하지 않는다. 출력은 요청 마켓의 두 통화 잔고만 포함한다. 주문 생성 경로·게이트·상수에는 연결하지 않는다.

**Upbit 수동 funding buy 러너 (hk 7378)**: 운영자 결정 `decision/2026-11-29/at-funding-buy-runner`.
`python -m scripts.upbit_funding_buy run --policy FILE`은 공개 호가와 서명된 주문 조건
조회로 현재 자산 잔고(가용 및 주문 잠금), 매수 필요 수량, 예산 내 예상 수량·수수료·총액,
첫 지정가 주문을 표시한다. 필수 JSON 필드는 `market`, `target_qty`, `total_krw`,
`max_price`, `deadline_kst`, `mode`다. `total_krw`는 수수료를 포함하며
`max_price`는 단위당 KRW 가격이다. 마감은 `+09:00`을 포함한다.
`mode="top_up"`은 시작 시 Upbit 잔고를 목표 수량에서 차감하고, `mode="new"`는
현재 잔고에 목표 수량을 추가 매수한다. 실주문에는 정확히 `UPBIT_FUNDING_BUY_ENABLED=true`와
실행별 `--confirm`이 모두 필요하다. 최대 정책 지출은 수수료 포함 1,000,000 KRW,
마켓은 KRW-USDT/BTC/ETH, 가격은 시작 최우선 매도호가 × 1.005 이하, 마감은 24시간 이하다.

   hk 7378의 명시 운영자 결정(`decision/2026-11-29/at-funding-buy-runner`)은 수동 Upbit funding buy CLI만 예외로 허용한다.
   `UPBIT_FUNDING_BUY_ENABLED` 정확히 `true` AND 실행별 `--confirm`, 계좌 지문, kill 파일,
   단일 송신 저널을 요구한다. 정책 예산 1,000,000 KRW 이하, KRW-USDT/BTC/ETH 지정가 매수만,
   시작 매도호가 × 1.005 이하, 마감 24시간 이하다. 목표 수량과 `mode`는 필수이며
   예산은 수수료를 포함한다. 기존 매수 검증과 손실매도 가드를 유지한다.

러너는 같은 호스트와 OS 사용자에서 하나만 실행한다. 상태는
`~/.local/state/auto_trader/upbit_funding_buy`에 보존한다. `status`는 최근 저널을 읽고,
`kill`은 신규 송신을 중단시키는 파일을 만든다. 종료 중에는 동일 계좌 지문에서 기존 주문의
취소를 시도한다. 저널과 실행 잠금은 동일한 상태 디렉터리를 공유해야 한다. 결과가 불명확한
claim은 신규 실주문을 막고, 동일 정책은 다시 시작할 수 없다. 저널은 운영자 조사에 보존한다.

가격은 공개 REST 또는 신선한 WebSocket 호가의 최우선 매수호가를 사용한다. 재호가는
10초에 한 번 이하, 최대 12회다. 마지막 10분 동안 `--cross-before-deadline`이 있을 때
정책 상한 이내의 최우선 매도호가를 검토한다. 기본은 최우선 매수호가 지정가다. 기존 주문 검증이 거부하면 사유·호가·최근 체결가를 기록하고 대기 주문을 유지한다.
송신 전 SQLite append-only claim을 커밋하고 그 키를 Upbit identifier로 사용한다.
재주문 전 주문 UUID로 취소 종결 및 부분 체결을 확인한다. 남은 주문 수량은 매수 필요
수량에서 브로커가 확인한 누적 체결을 빼고, 수수료를 포함한 잔여 예산으로 추가 제한한다.
최우선 매수호가가 상한을 넘거나, 잔여 예산으로 최소 주문을 낼 수 없거나, 주문 상태가
불명확하면 신규 주문을 중단한다. 동일 claim은 재송신하지 않는다. 최종 보고는 확인한
매수 수량, 남은 수량, 시작 중간가·매도호가 대비 체결 평균가 bp를 담는다. 미해결 주문이
있으면 수량은 마지막 확인 기준으로 표시한다. 자금 이체 및 스케줄 연결은 없다.

반복 top-up 정책은 후속 작업이다. Binance 부족 상태가 장기화되어 Upbit 매수가 반복되지
않도록 이미 확보한 수량과 이체 중 수량을 모두 집계해야 한다.

- **표면**: `upbit_decisions`(순수 규칙 — `check_storable`/`decide_upbit_child`/`check_before_send`/`evaluate_operator_exit`) · `upbit_store`(저널 writer) · `upbit_gateway`(순서) · `upbit_shadow_forwarder` · `upbit_live_forwarder` · `mandates`(위임장·철회·운영자 청산 writer) · `account_control`(계좌 kill) · `order_evidence`(주문 증거 writer) · `upbit_query`. sleeve 쪽은 `app/services/strategy_sleeves/{intent_orders,exit_handoffs,account_binding}.py`, 제안 경로 훅은 `app/services/order_proposals/exit_handoff_card.py`.
- **명령**: `scripts/execution_mandates.py`(propose/revoke/exit/control/list), `scripts/execution_intent_upbit_resolve.py`. 둘 다 preview 기본이고 `--commit` 이 있어야 쓴다. 🔴 스케줄러 등록 없음.
- 🔴 **v2 실주문 조건 (I7, §8.2-4)**: `EXECUTION_INTENT_GATEWAY_ENABLED` 정확히 `true` + 호출별 confirm 헤더(기존) AND `EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED` 정확히 `true`(기본 false) AND intent `execution_mode='live'` AND 위임장 `mode='live'`(미철회·미만료) AND sleeve 상태 `live` AND 계좌 kill 행 `ACTIVE`. live 스위치가 꺼지면 이 프로세스는 Upbit 주문 함수를 submit·cancel 어느 것으로도 부르지 않는다(행도 남기지 않는다). kill 행은 마이그레이션이 `GLOBAL_FREEZE` 로 심고, 행 부재·읽기 실패도 freeze 다. v2 cancel 은 kill·만료·위임장 철회·인계를 보지 않지만 계좌 지문은 본다 — 설정된 Upbit 계좌가 위임장의 `account_ref` 와 다르거나 읽지 못하면 DELETE 를 보내지 않고 `not_sent`(`account_mismatch`)다. 이 대조는 주문 계층에 들어가기 전에 한 번, 그리고 transport 의 pre-send hook 에서 rate limiter 대기 뒤 DELETE 직전에 한 번 더 한다(submit 과 같은 자리). hook 이 정상 반환하지 않았으면 요청이 없었으므로 `not_sent` 이고, 반환한 뒤의 실패는 `uncertain` 이다. v3 조건은 위 hk 8500 절이다.
- 🔴 **v2 위임장 없이 주문 없음 (I1, I3, B11)**: v2 intent 는 저장 시점과 child 예약 시점 둘 다 위임장 안에 있어야 한다(계좌·sleeve·전략·`strategy_code_sha`·mode·심볼 일치, 만료·TTL·가격 폭 이내, 매수는 `per_intent_max_notional_krw` 이하). DB 트리거가 같은 대조를 INSERT 에서 반복한다. 위임장 상한은 D9 값(480,000 KRW · 동시 4건 · 30bp · 12시간 · 91일)이 코드 상수 천장이며, 넓히려면 새 결정이 필요하다. 위임장·철회·운영자 청산 행은 append-only 다.
- 🔴 **v2 잠금 순서**: 저널 키 advisory lock(`lock_child_key`) → sleeve advisory lock → 위임장 행 `FOR UPDATE` → intent 행 `FOR UPDATE`. 키 잠금은 kis_mock·upbit_live 두 예약이 가장 먼저 잡아 예약 행 커밋까지 유지한다. 행을 남기지 않는 형태 거부(`child_shape_invalid_for_account`)는 같은 키 잠금을 얻은 뒤에만 키를 조회하므로, 같은 키의 예약이 INSERT 하고 아직 커밋하지 않은 동안 확정 거부를 답하지 않는다(커밋된 키는 `conflict`, 잠금·조회 실패는 503). 철회·예약·인계 claim·카드 dispatch 가 같은 sleeve 잠금을 쓴다. 철회 커밋 이후에 예약되는 child 는 전부 거부되고, 이전에 예약된 child 는 `revoke` 명령이 목록으로 출력한다(B10).
- 🔴 **shadow 는 보낼 수 없다 (I6)**: forwarder 는 intent 의 `execution_mode` 로만 고른다. shadow forwarder 모듈의 import 폐쇄에는 브로커·주문·DB 모듈이 없고(`test_the_shadow_forwarder_import_closure_holds_no_order_code`), 저널 트리거가 shadow intent 의 `broker_order_id`·`accepted`·`uncertain` 을 거부한다. `shadowed` child 는 지정가 전량 체결로 가정한 가상 보유(`shadow_positions`, FIFO)일 뿐 체결이 아니다. 가상 체결의 FIFO 순서는 sleeve 잠금 아래 발급되는 저널 id 순이다(`SleeveFill.fifo_rank`) — `created_at` 은 예약 트랜잭션의 시작 시각이라 실제 예약 순서와 다를 수 있다. 원장 체결의 순서는 그대로 원장 시각이다.
- 🔴 **한 번 전송, 불명은 재전송 없음 (I5, B29)**: child 키가 Upbit `identifier` 다(40자 초과 키는 거부). 저널 행이 전송 전에 커밋되고, 같은 키는 첫 답을 재생한다. pre-send hook 이 정상 반환하기 전에 멈춘 요청만 `not_sent`(닫힌 사유 목록, DB 트리거가 강제)이며 재생 답은 `refused` 다. hook 이 반환한 뒤의 실패·예외는 전부 `uncertain` 이다.
- 🔴 **승인한 가격·수량 = POST 본문 (B2, B28)**: 게이트웨이는 `app/core/upbit_tick.py`(Upbit 공개 호가표)로 가격을 검증하고 `PrevalidatedCryptoWire` 로 넘긴다. 주문 계층은 그 경우 `adjust_price_to_upbit_unit` 을 건너뛰고, 보내려는 가격·수량 문자열이 승인값과 다르면 요청을 만들기 전에 거부한다. 다른 호출자의 동작은 그대로다.
- 🔴 **손실매도 가드·쿨다운은 그대로다 (I10, B9)**: 게이트웨이는 같은 입력을 먼저 읽을 뿐이다 — 매도 지정가 < 계정 평단×1.01 이면 `loss_sell_requires_card`, 평단 미증명이면 `avg_price_unproven`, 쿨다운 심볼 매수는 `cooldown_active` 로 전송하지 않는다. 하위 `place_order` 가드는 2차로 그대로 돈다. 이 경로에 가드 우회 컨텍스트를 만들지 마라(D5).
- **sleeve (I4, I8, I9, S1, S7)**: 위임장은 생성 때 `execution_path='go'` 로 고정된 빈 Upbit sleeve 에만 붙는다(`card` sleeve·이력 있는 sleeve·이미 위임장이 있는 sleeve 는 서비스와 트리거가 거부). 매수는 예산·손실 한도·미측정(= 거부), 매도는 증명된 자기 보유 이하·(sleeve, 심볼)당 열린 매도 intent 하나(S2). go sleeve 의 체결 귀속은 child 의 Upbit 주문 uuid 로 하고(`load_sleeve_inputs` 의 두 번째 출처) `card` sleeve 의 결과는 바뀌지 않는다. 주문의 종결은 `review.execution_child_order_evidence` 의 최종 브로커 상태로만 증명한다 — 행 부재·조회 실패는 미해결이고, 미해결 주문은 그 심볼의 새 intent 를 막는다(B5). 저널 행은 절대 바뀌지 않는다. 브로커가 종결을 보고한 child 도 그 누적 체결량이 원장 귀속 합계와 같아질 때까지는 미증명 주문이다(sleeve 보유·손익 미측정, 그 심볼 매도 거부). shadow intent 의 child 는 저널 상태와 무관하게 shadow 다 — `sending` 에 남은 행은 같은 키가 다시 오면 `shadowed` 로 끝나고 브로커 조회 대상이 아니다.
- 🔴 **청산 인계 (S5, O1~O4)**: 손실매도 거부는 같은 트랜잭션에서 `review.execution_exit_handoffs` 를 `open` 으로 연다(shadow 는 열지 않는다, B21). 인계가 닫히기 전에는 그 sleeve·심볼의 새 intent 와 submit 이 `exit_handoff_active` 로 거부된다. go sleeve 를 태그할 수 있는 제안은 `ready_for_card` 인계를 claim 한 카드 하나뿐이고(조건부 UPDATE, sell rung 정확히 1개·예약 수량 이하를 COMMIT 시점 트리거가 확인), 그 카드는 자동승인되지 않는다. 카드의 계좌 지문은 claim·dispatch·전송 fence·POST 직전 네 번 위임장과 대조한다. 🔴 카드의 실전송 전에 `send_attempts` 가 sleeve 잠금 아래 별도 트랜잭션으로 커밋된다 — 승인 코어가 롤백돼 제안이 `pending_approval` 로 보여도 이 수는 남는다. 앞선 시도가 미전송으로 증명되지 않았으면 다음 시도는 세지 않고 전송도 하지 않는다(`exit_handoff_prior_attempt_unresolved`, 트리거도 거부) — 되살아난 카드를 다시 눌러도 POST 는 한 번이다. 같은 UPDATE 가 `fills_unmeasured` 를 세우므로 카드가 전송됐을 수 있는 순간부터 그 sleeve 는 미측정이고(예약된 매수도 전송 직전에 다시 읽어 `not_sent`), 미전송 증명이나 브로커·원장 일치만 이를 푼다. 그 sleeve 의 live 매수 child 가 예약만 되고 결과가 없는 동안(`sending`, 브로커 종결 증거 없음)에는 fence 가 거부한다(`exit_handoff_buy_in_flight`) — sleeve 잠금 아래에서 매수는 fence 보다 먼저 예약돼 여기서 보이거나, 나중에 예약돼 미측정 sleeve 로 거부된다. 인계 복귀(`ready_for_card`)는 제안이 무전송 종결 + nonce 무효 + rung 에 브로커 식별자 없음 + 모든 시도가 미전송으로 증명된 경우뿐이다. 카드의 전송이 요청을 만들지 않았음이 증명되면 — fence 가 claim 과 "이전 시도 전부 미전송 증명"을 잠금 아래 확인한 뒤 세지 않고 거부했거나(`exit_handoff_buy_in_flight`·`exit_handoff_account_mismatch`), 센 시도가 hook 반환 전에 멈춰 미전송 기록이 커밋된 경우 — 카드 송신 경계가 claim 에 결속된 `CardProvenUnsent` 를 돌려주고, 승인 트랜잭션이 식별자 조회 없이 그 rung 을 `rejected`(키·주문번호 없음)로 끝낸다. 승인이 소비한 nonce 는 그대로 소비된 채라 그 카드는 다시 승인되지 않고, 다음 settle 이 인계를 `ready_for_card` 로 돌린다. 미해명 시도·claim 상실·fence 커밋 실패·미전송 기록 실패·hook 반환 뒤의 오류는 증명이 아니며 지금처럼 식별자 조회로 분류한다(조회 불능은 `unverified`, 인계 유지). 🔴 이 종결은 window block 복귀 경로(`restore_approval_after_window_block`)를 타지 않는다. W5 사전 코어 dead_letter 는 제안을 바꾸지 않으므로 인계는 `card_claimed` 로 남고 두 번째 카드는 만들어지지 않는다. 전송됐을 수 있는 카드는 브로커 최종 누적 체결량과 원장 귀속 합계가 같을 때만 정산되고, 하나라도 읽지 못하거나 다르면 `fills_unmeasured` 가 서며 그 sleeve 전체가 미측정이 되어 모든 매수가 거부된다.
- **운영자 청산 (S6)**: `execution_mandates.py exit` 가 1시간짜리 append-only 행과 그 행을 가리키는 매도 intent(`origin='operator_exit'`)를 만든다. 이 intent 만 sleeve 상태·위임장 만료·철회를 보지 않고 `evaluate_operator_exit` 하나로 저장·예약·전송 직전에 판정된다. 위임장의 가격 폭(`price_band_bps`)과 intent 수명(`max_intent_ttl`)은 그대로 적용되고 INSERT 트리거도 같은 두 조건을 본다. 수명은 intent 가 저장되는 시각부터 센다: `store_intent_for_operator_exit` 가 범위 잠금을 얻은 뒤 DB 시계를 읽어 그 시각으로 만기(`min(exit 행 만기, 저장 시각 + max_intent_ttl)`)를 정하고 같은 시각을 행의 `created_at` 으로 쓴다. 이후의 수명 판정과 트리거는 `created_at` 기준이며, 트리거는 `created_at` 을 그 트랜잭션의 시작과 INSERT 시점 사이의 값만 받고 이미 지난 만기를 거부한다. kill·live 스위치·열린 인계·보유·계좌 지문은 그대로 적용된다.
- **live 위임장 (D2, D17)**: 3795 §3.5 승인 카드가 없으므로 임시 경로다 — preview 가 자격증명 지문과 그 자격증명으로 읽은 잔고 요약, `content_sha256` 을 보여 주고, `--commit` 은 그 지문·해시의 재입력과 해시를 기록한 hk 결정 doc 키(`--approval-ref`)를 요구한다. 지문을 계산할 수 없으면 live 위임장을 만들 수 없다. shadow 위임장은 `--commit` 만으로 만든다(D12).
- **테스트**: `tests/services/execution_intent_gateway/test_upbit_*.py`(`test_i1_*`~`test_i10_*` 포함), `tests/services/strategy_sleeves/test_{intent_orders,exit_handoffs}.py`, `tests/services/order_proposals/test_exit_handoff_card.py`, `tests/scripts/test_execution_{mandates_cli,intent_upbit_resolve}.py`, `tests/core/test_upbit_tick.py`. 트리거·claim·fence·settle 은 `test_upbit_db.py`(CI).

### Execution Ledger HTTP Ingest (fillwire P0)

체결 수집 Go 데몬 `fillwire` 로의 이관을 위한 **P0 계약**. Go 는 DB 에 직접 쓰지 않고
auto_trader 의 토큰 인증 HTTP 표면으로 원장에 넣는다. 이 단계는 계약 + Python 모니터
sink 스위치까지이며 **Go 0줄 · Redis Streams 0줄 · 스케줄러 0건 · 마이그레이션 0건**이다.
- hk 4186 운영자 결정(2026-11-12, `decision/2026-11-12/at-operator-merge-rule16-q22`)은 `execution_ledger`의 `filled_at_basis`·`fee_basis`·`tax_amount` 추가형 마이그레이션과 writer 값 채우기만 예외로 허용한다. 멱등키·항목별 savepoint·원장 커밋 권한·기존 재전송 갱신 동작은 유지한다.
  새 행은 `fee_basis`로 실측 수수료와 미제공을 구분하며 Toss 수수료와 세금을 분리한다. `filled_at_basis`는 확인된 체결·주문·관측 시각을 구분하고 fillwire는 서버에서 프레임 시각 일치 시에만 체결 시각으로 기록한다. 과거 행은 `fee_basis IS NULL`로 식별하며 같은 키 재전송 시 수수료·통화와 세 새 열을 보존하되 다른 열의 기존 갱신 동작은 유지한다.

- **엔드포인트**: `POST /trading/api/execution-ledger/fills/ingest` (배치 1..200),
  `POST /trading/api/execution-ledger/reconcile/trigger` (dry_run 기본 true)
- **Kiwoom 모의 행 (hk 4734, 3797 T-P4)**: `execution_ledger.broker` CHECK 는
  `('kis','upbit','toss','kiwoom')` 이고 `execution_ledger_reconcile_runs.broker` 는
  `('kis','upbit','kiwoom')` 다. 두 CHECK 은 `NOT VALID` 로 추가되고 별도 후속
  리비전(`20261115_hk4734_kiwoom_validate`)이 `VALIDATE CONSTRAINT` 로 스캔을 떠맡는다 —
  ACCESS EXCLUSIVE 를 잡은 채 기존 원장을 스캔하지 않는다. full run 은
  `execution_ledger_reconcile_runs` 에 `broker='kiwoom'`·`notes='kiwoom_mock_full'` 행을
  남긴다. Kiwoom 모의 체결은 full 대사(`--apply`, 두 게이트)만
  `broker='kiwoom'`·`account_mode='mock'`·`venue='krx'`·`source='reconciler'` 행을 쓰고,
  델타는 브로커 누적 체결수량에서 이미 기록된 수량을 뺀 값이며 `fill_seq` 는 그 델타의
  결정적 해시다(재실행은 새 행 0). 한 행의 가격은 그 델타의 실제 가격이며 브로커 누적
  평균(VWAP)을 델타 수량에 그대로 붙이지 않는다 — `(누적수량×누적평균 −
  기존수량×기존평균)/델타수량` 으로 구하고, 기존 누적 평균을 모르면 부킹을 거부한다
  (부킹된 명목 합은 브로커 누적 명목과 같아진다).
  Kiwoom 모의 TR 은 수수료·체결 시각을 주지 않으므로
  `fee_basis='not_provided'`·`filled_at_basis='observed_at'` 이고 0 으로 채우지 않는다.
  **hk 5642 — `fill_seq` 에 거래일이 들어간다**: 키움 주문번호는 계좌+거래일 안에서만
  유일하므로 새 행의 `fill_seq` 입력에는 place 원장의 `trading_day` 가 포함된다(같은
  번호·같은 누계라도 다른 거래일이면 다른 행). 멱등키 열(`broker, account_mode, venue,
  broker_order_id, fill_seq`)은 바뀌지 않고 기존 행은 재작성하지 않는다 — 재실행의 중복
  방지는 키가 아니라 주문 행의 이미 부킹된 누적 수량(델타 0 이면 builder 에 도달하지
  않는다)이다. sleeve 판독은 체결의 거래일을 `raw_payload_json.ledger_id` 가 가리키는
  place 원장 행의 `trading_day` 에서만 얻고, 그 증명이 없으면 추론 없이
  unattributed/unmeasured 로 남긴다(`kiwoom_fill_day_unknown`) — 관측 시각(`filled_at`)으로
  거래일을 정하지 않는다. 같은 이유로 `review.trades` 의 누적 행은 주문의 `trading_day` 로
  날짜가 찍히고, 유니크 키가 `(account, order_id)` 라서 다른 거래일의 같은 번호는 그 행을
  갱신하지 못한다(같은 날의 누적 갱신만 계속 동작하고, 다른 날 체결은 trade id 를 받지 않아
  어떤 저널도 이전 날 행을 가리키지 않는다). trade 행을 쓰지 못한 체결은 조용히 넘어가지
  않는다 — 저널은 그대로 진행되지만 원장 행의 `last_reconcile_detail` 에
  `trade_row_unrecorded` 수동 검토 표시가 추가된다. 최초 사유는
  `trade_row_other_trading_day`(다른 거래일 소유) 또는 `trade_row_day_unavailable`(일자 판독 불가)이며,
  매도 잔여 해소와 원장 종결 뒤에도 보존한다.
  🔴 **저널 투영은 델타 부킹과 같은 트랜잭션이다 (hk 4802).** full 대사는 부킹한
  `execution_ledger` 델타마다 `(account, order_id)` 단일 누적 `review.trades` 행을
  upsert 하고 `account='kiwoom_mock'`·`account_type='mock'` 의 `TradeJournal` 을
  쓴다 — 매수 델타는 주문의 active lot 을 만들거나 implied 델타가로 수량·가중평균을
  키우고, 매도 델타는 공유 FIFO 헬퍼(`_close_journals_on_sell`)로 lot 을 종결해
  부분매도는 lot 분할·실현손익을 기록한다. `journaled_qty`/`journaled_avg` 진척은
  원장 행의 `last_reconcile_detail` 에 부킹 진척과 별도로 커밋되고, 둘은 항상 한
  트랜잭션이다(저널 실패는 부킹도 롤백한다). 체결이 커밋됐는데 저널이 덜 쓰인 행은
  종결·open 을 가리지 않고 journal recovery 로 다시 스캔돼 잔여분을 저널한다.
  🔴 매도가 활성 lot 을 넘어서면(`unmatched_quantity > 0`) 매칭된 수량만 종결하고
  진척을 매칭분까지만 올린다 — 미매칭분은 `unmatched_sell_quantity` 수동 검토
  사유와 첫 미매칭 시각(`unmatched_sell_since`)을 남기고 다음 대사가 재시도하며,
  결코 부킹보다 먼저 journaled 로 표시하지 않는다. 재시도된 잔여 매도는 그 시각
  이전에 만들어진 lot 만 종결할 수 있다 — 나중 매수로 만들어진 lot 을 더 오래된
  매도에 소급 소비해 이미 보유 중인 포지션의 실현손익을 기록하지 않는다.
  recovery 스캔은 journaled/manual-review 마커가 있는 행만 대상으로 하고 open
  행 뒤에 정렬한다 — hk 4802 이전 부킹 이력은 소급 저널하지 않고, 영구 미매칭
  행이 open 스캔을 굶기지 않는다. 잔량 0 인 부분 체결(`filled < ordered`,
  `ord_remnq=0`)은 브로커 marker(만료/거부/취소 —
  취소는 자기 승인 취소 요청 필요)가 있으면 체결을 실은 terminal verdict 로 분류되고,
  그 verdict 는 **full 모드에서만** 델타 부킹 → 종결로 이어진다. 종결은 그 verdict 의
  `filled_quantity` 전량이 부킹되어 행의 누적 체결수량과 정확히 같을 때만 허용되고,
  아니면 `fill_not_booked` 로 거부해 행을 open 으로 남긴다(체결을 부킹하지 않는
  terminal_only·US 는 지금처럼 `deferred_fill_booking` 으로 보고만 하고 닫지 않는다 —
  부킹 불가 범위에서 닫으면 체결이 영구히 유실된다). 같은 누적 수량에 다른 평균가가
  오면 부킹을 거부하고 `avg_fill_price` 를 덮어쓰지 않는다 — 부킹된 평균이 다음 델타의
  기준가이기 때문이다(`average_price_changed_without_fill`). 상세·status 두 행의 terminal
  marker class 가 서로 다르면(취소 vs 만료 등) 분류는 `unknown`
  (`conflicting_terminal_markers`)이다. 이 행들은 외부 HTTP
  ingest 대상이 아니며 이 예외는 위 멱등키·savepoint·
  원장 커밋 권한 규칙을 바꾸지 않는다.
- **라우터/스키마**: `app/routers/execution_ledger_ingest.py`,
  `app/schemas/execution_ledger_ingest.py`
- **공유 서비스**: `app/services/execution_ledger/fill_ingest.py` (upsert + 다운스트림
  오케스트레이션 — 모니터와 HTTP 라우터가 **같은 함수**를 쓴다),
  `app/services/execution_ledger/fill_sinks.py` (`WS_LEDGER_SINK`),
  `app/services/reconcile_trigger.py` (재연결 트리거 + dedupe)
- **미들웨어**: `app/middleware/auth.py` — `EXECUTION_LEDGER_INGEST_PATH_PREFIX`
  (`EXECUTION_LEDGER_INGEST_TOKEN` 미설정 403 · 오류 401 · 세션 쿠키 대체 불가)
- **런북**: `docs/runbooks/execution-ledger-ingest.md`

**계약/경계**:
- 멱등키는 기존 DB unique key `(broker, account_mode, venue, broker_order_id, fill_seq)`
  **그대로**. `venue`/`account_mode` 를 빼지 말 것. 같은 payload 재전송은 `unchanged` +
  같은 `row_id` 라 **부분 재전송이 안전**하다.
- 항목별 savepoint — 한 fill 의 검증/DB 실패가 배치의 다른 fill 을 롤백하지 않는다.
  응답 항목은 정확히 `{status, row_id, reason}` 이며 요청 순서와 대응한다.
- 🔴 **현재 ingest의 행 출처는 `websocket`**이다. 항목 검증에서 `fillwire_rest`를 거부하고
  수락한 행의 출처는 라우터가 `websocket`으로 고정한다. envelope `source`(`fillwire`/
  `websocket_monitor`)는 transport provenance이며 행 출처로 쓰지 않는다.
- **hk 8943 F0 배포 후** 토큰 ingest는 Fillwire의 REST 복구 체결을 수락하고 행 출처
  `websocket` 또는 `fillwire_rest`를 기록한다(`decision/2026-12-14/at-hardrule-cleanup`).
  R16의 F0 마이그레이션 예외는 `execution_ledger.source` CHECK에 `fillwire_rest`를
  추가하는 범위다. 해당 스키마와 라우터가 모두 배포되기 전에는 이 출처를 보내지 않는다.
  **outer `source_run_id` 가 transport run authority**이며 item 값을 이긴다.
- `raw_payload_json` 은 optional. 없으면 canonical 필드로 `FillOrder` 를 재구성해
  **알림은 그대로 나간다**. raw frame 은 Upbit 누적 `executed_volume` 같은 추가 문맥용이며
  없다는 이유로 알림을 생략하지 않는다.
- KIS fillwire raw `{tr, fields, received_at}` 는 국내 `H0STCNI0`/`H0STCNI9`
  공식 인덱스로 검증·정규화한다(hk 2676). 비체결·오류·해외 TR 은
  `KisFillwireFrameError` 로 드러내고 canonical 폴백으로 숨기지 않는다.
  HTTP 알림 전 raw의 심볼·side·주문번호·정확한 Decimal 수량/가격을 canonical 행과
  대조하고 국내 instrument/KRW를 확인한다. 불일치는 알림 없이 커밋 후 오류로
  드러낸다. 계좌 라벨은 canonical account_mode에서 가져오며 mock은 `mock`이다.
  이 알림 재구성 실패는 커밋 후 다운스트림 오류이며 원장·응답을 롤백하지 않는다.
  해외 구독·liveness 대체는 fillwire hk 2680 별건이고 `at-kis-ws` 은퇴는 보류다.
- 🔴 **원장 커밋이 권한자.** 다운스트림(알림·rung 투영) 실패는 커밋된 fill 을 rejected 로
  세탁하거나 롤백/재삽입하지 않는다.
- **체결 알림의 의도·슬리피지 줄 (hk 2834)**: 알림 직전 `resolve_fill_intent`(읽기 전용
  3 SELECT, 커밋 0, never raises)가 `order_id` 로 rung 을 찾는다. 결과는 `matched` /
  `no_match`(`의도: 기록 없음(직접 주문)`) / `lookup_failed`(`의도: 조회 실패`, 알림은 나간다)
  셋 중 하나다. 기준가는 지정가 주문이면 `rung.limit_price`, 시장가 주문이면
  `source_asof.auto_approved.eligibility[rung_index].current_price`(eligible 결정) 뿐이다.
  수동 승인은 승인 시점가를 저장하지 않으므로 슬리피지 줄이 없다. 임의로 `notional` 등에서
  가격을 역산하지 않는다. 알림 억제 규칙·50,000원/50 USD 임계값은 바뀌지 않는다.
  `account_mode` 는 KIS 알림 경로에서 전달되지 않아 KIS 조회는 모드 필터 없이 `order_id` 만
  쓴다(후속: 모의/실계좌 주문번호 충돌 가능성 — 보고서 참조).
- reconcile 트리거는 **기존 커널만** 호출(KR=`kis_live_reconcile_orders_impl`,
  US/crypto=`live_reconcile_orders_impl`). `reason` 은 exact literal `"reconnect"`.
  `backfilled` 는 **실제 커밋된 booking**(`action=booked*`)만 세며 **dry-run 은 항상 0**.
  같은 market 60초 dedupe(프로세스 로컬 monotonic, 동시 요청도 커널 1회 진입).
- **`WS_LEDGER_SINK=db|http`(기본 `db`)**: `http` 는 같은 정규화 upsert 를 localhost
  ingest 로 POST 하고 **다운스트림은 API 서버가 소유**(모니터 중복 실행 없음). 단
  sink 소유권은 `http` **AND** `EXECUTION_LEDGER_COMMIT_ENABLED` 이며, gate off 면
  sink 가 아예 호출되지 않으므로 모니터가 알림을 계속 소유한다(알림 1회, write 0). 실패는
  bounded 재시도 큐 → 소진/큐 상한 시 **직접 DB 로 fail-open** + `sink_fallback` 증가,
  종료 시 flush. 남는 유실 경계는 DB fallback 자체 실패뿐이며 ERROR + `sink_fallback_failed`
  로 드러난다.
- 🔴 **`WS_LEDGER_SINK_URL` 은 토큰을 실어 보낸다**: scheme `http` + loopback host
  (`127.0.0.1`/`localhost`/`::1`) + **정확한** ingest path + userinfo/query/fragment 금지를
  **생성 시와 전송 직전 두 번** 검증하고 `follow_redirects=False` 를 명시 고정한다. 거부된
  URL 은 **소켓을 열기 전에** DB 로 fail-open 하며 로그에 토큰·URL 을 남기지 않는다.

### Execution Ledger Quarantine (#1175)

websocket 탭이 KIS H0STCNI0 **접수** 통지(`CNTG_YN=1`)를 체결로 기록한 phantom 행을
삭제·수동 UPDATE 없이 **격리**한다. fillwire 디코더 수정은 별건(#1172).

- **CLI**: `scripts/quarantine_execution_ledger_rows.py` — preview 기본, `--commit` 적용,
  `--ids` 정확한 10진 id 만(범위·패턴·부호·공백·중복 거부), `--reason`/`--actor` 필수,
  DB 는 `--database-url-env NAME`(권장) 또는 `--database-url` 로 명시(값 출력 금지)
- **서비스/쓰기**: `app/services/execution_ledger/quarantine.py`(순수 판정 + 트랜잭션) →
  `ExecutionLedgerRepository.rows_by_ids`/`mark_quarantined`/`append_quarantine_events`
  (레포지토리가 유일한 쓰기 표면)
- **적격(전부 통과해야 배치 전체 진행)**: 존재 · 미격리 · `source=websocket` · `broker=kis` ·
  `account_mode=live` · `equity_kr` · 저장된 `raw_payload_json` 이 `tr=H0STCNI0` 프레임이고
  `fields[13]`(CNTG_YN) 이 정확히 `1` · 프레임 주문번호/종목이 행과 일치. 하나라도 부적격이면
  **배치 전체 거부·무변경**, 전부 이미 격리면 no-op. `CNTG_YN=2`(실체결)는 항상 거부
- **스키마**: `execution_ledger.quarantined_at/quarantine_reason/quarantined_by`(nullable) +
  CHECK 2종(all-or-nothing · `source='websocket' AND broker='kis'` 만) + append-only
  `review.execution_ledger_quarantine_events`(ledger_id UNIQUE, FK 없음). 마이그레이션
  `20261001_t1175_ledger_quar`, downgrade 는 격리를 잃는다
- 🔴 **격리 행은 terminal**: 트리거가 격리된 행의 모든 UPDATE·DELETE 와(격리 행이 있는 동안)
  TRUNCATE 를 `restrict_violation` 으로 거부한다. 같은 키로 들어오는 변경된 쓰기(바뀐 phantom
  재생, 우연히 키가 같은 실체결·reconciler 행)는 덮어쓰거나 숨기지 않고 **거부되어 운영자 검토로
  드러난다**(HTTP ingest 항목 `rejected` + 경고 로그, reconcile run 실패·`error_summary`).
  동일 재생은 `unchanged`. ingest 경로(repository upsert·commit_fill·router)는 이 기능으로
  바뀌지 않았다. tombstone/재격리 로직은 r4(hk 1224=A)에서 제거
- 🔴 **리더 계약**: fill/lot/evidence/리포트로 원장을 읽는 모든 함수는
  `execution_ledger_in_effect()`(`quarantined_at IS NULL`)를 AND 한다. 업서트 식별 읽기
  (`get_by_key`)·id 워터마크·격리 도구 자신만 예외이며,
  `tests/services/execution_ledger/test_quarantine_mutants.py` 가 디스크에서 리더를 세어
  필터 또는 예외 선언이 없는 새 리더를 red 로 만든다
- **시드 주의**: 격리 전 phantom 이 있는 상태로 깎인 opening seed 는 격리로 고쳐지지 않는다
  (seed 스크립트 preview 재실행 필요)
- **런북**: `docs/runbooks/execution-ledger-quarantine.md`. 실DB 실행은 설계 세션이 맡는다

### Execution Ledger 교차 소스 중복 체결 (ROB-1379)

fillwire(H0STCNI0 프레임 해시)·in-app 모니터(자체 seed 해시)·reconciler(`ord_dt|ord_tmd|…`
해시)가 같은 체결에 서로 다른 `fill_seq` 를 만들어 `uq_execution_ledger_fill` 을 통과하던
물리 중복을 막는다. 🔴 **멱등키는 그대로**다 — 키 축소·`venue`/`account_mode` 제거 없음,
외부 ingest 출처 규칙·항목별 savepoint·원장 커밋 권한자 불변, 마이그레이션 0.

- **정본 모듈**: `app/services/execution_ledger/supersede.py` — 주문 identity
  `(broker, account_mode, instrument_type, symbol 키, side, currency, 선행0 정규화 주문번호,
  KIS 거래일)`. `fill_seq`·`venue`·정확한 시각은 의도적으로 제외(KIS US websocket 은 거래소
  코드가 없어 `krx`, reconciler 는 `NASD`). KIS 주문번호는 날짜를 넘어 재사용되므로 KR=KST
  날짜, US=US 거래일(20:00 ET 롤오버, `kis_lots.us_trading_day_window`). Upbit(UUID)는 날짜 없음.
  US 심볼 키는 `app/core/symbol.py` `to_db_symbol` 만 쓴다.
  Kiwoom 모의 `ord_no` 도 선행0 정규화 대상으로 등록됐다(hk 4734) — 숫자 주문번호의 자릿수
  표기 차이가 같은 주문을 둘로 가르지 않는다. Kiwoom 은 websocket 출처가 없어 투영 중복
  넘김 대상이 아니고, 이 등록은 기존 KIS/Upbit/Toss 규칙을 바꾸지 않는다.
- **쓰기 측 (`ExecutionLedgerRepository.upsert_fill`)**: 자기 키 행이 **없는** 새 websocket
  체결이고, 같은 identity 의 in-effect `reconciler` 행이 브로커 증거로 **주문 종결**을 증명하며
  (KIS KR `rmn_qty==0` + `tot_ccld_qty==booked`, KIS US `nccs_qty==0` + `ft_ccld_qty==booked`,
  Upbit `state∈{done,cancel}` + `executed_volume`), **그 identity 의 reconciler 행 수량 합이 최종
  체결수량과 정확히 같고**(종결 ≠ 완결: Upbit reconciler 는 trade 시각 창 안의 trade 만 행으로
  남기므로 종결 주문이라도 trade 가 빠질 수 있다 — r1 B1), 체결 수량 ≤ 최종 체결수량일 때만
  insert 하지 않고 `unchanged` + 그 reconciler 행 id 를 답한다(복수면 최저 id — 재전송 결정적).
  그 외 전부(살아있는 주문·필드 부재/판독 불가·per-fill 행·합계 불일치·manual_import·수량 초과·
  다른 날짜)는 기존대로 insert. 🔴 살아있는 주문을 cover 로 쓰면 이후 새 부분체결이 유실되므로 종결 증명 없이는 절대
  건너뛰지 않는다. 기존 키 재전송은 자기 행 그대로(`unchanged`/`updated`). fillwire 는 미지의
  status 를 거부하므로 새 status 값을 만들지 않는다.
- **읽기 측**: `net_quantity_by_match_key_since`(opening seed) 와 `position_before_fill`(kick
  filter) 은 authoritative(`reconciler`/`manual_import`) 행이 같은 identity 를 덮는 websocket
  행을 합산하지 않는다(`supersede_provisional`; 행은 디스크에 남는다). seed 리더는 cutover
  2일 전부터 authority 를 읽어 주문 시각에 찍힌 reconciler 행도 cover 로 본다.
  `position_before_fill` 의 `rows_before` 는 superseded 행도 센다(키 관측 증거). `kis_lots`·
  `query_service` 의 기존 supersede 규칙·골든은 변경 없음.
- **알려진 트레이드오프**: 종결 reconcile 이후 처음 도착한 websocket 체결(예: fillwire 백로그
  flush)은 `unchanged` 라 알림·fill-handoff 행이 생기지 않는다. websocket↔websocket 중복
  (fillwire 와 모니터 동시 가동)은 공유 체결 식별자가 없어 범위 밖이며 reconcile 후 supersede 된다.
- **테스트**: `tests/services/execution_ledger/test_supersede.py`(순수),
  `test_cross_source_dedupe_db.py`(실제 ingest 라우트·모니터 DB sink·reconciler 경로, 양방향·재전송·
  날짜 재사용·뮤턴트).

### dots 이력 익명화 export (ROB-1438)

외부 리서치 세션 dots 용 주문·체결 이력 export. desk 가 손으로 실행해 Drive `auto_trader/dots/` 에 올린다. 🔴 스케줄러·쓰기 경로·브로커 호출 없음.

- **CLI**: `scripts/export_dots_history.py` — `--database-url-env` 필수, 솔트는 `--salt-file`(repo 밖·owner 전용) 또는 `--salt-env`, 기본 창은 최근 6개월
- **패키지**: `app/services/dots_history_export/` — `spec`(닫힌 컬럼·값 형태) · `reader`(명시 컬럼 SELECT, `REPEATABLE READ READ ONLY`) · `projection`(순수 변환, HMAC 해시) · `leak_check` · `publish`(staging 후 재검증·원자적 게시, manifest)
- **런북**: `docs/runbooks/dots-history-export.md` (read-only MCP 옵션 설명 포함 — 문서만, 활성화 아님)

**계약**:
- 🔴 **출력 컬럼은 `spec.py` allowlist 뿐**이다. 계좌번호·브로커 주문번호·브로커 계좌 식별자·자격증명은 내보내지 않고, id 는 솔트 해시(`order_ref` 등)로 바꿔 테이블 간 join 을 유지한다. raw 응답·thesis·notes·reason 등 payload/산문 컬럼은 SELECT 자체를 하지 않는다. 라벨은 짧은 ASCII·공백 없음·식별자 모양 아님일 때만 복사하고 나머지는 `oth_` 해시이며, `void_reason` 은 코드만 남긴다(뒤는 raw 예외 문자열일 수 있음)
- 🔴 **leak check 는 fail-closed**: 행 단계와 staging 파일 재독 단계 둘 다 통과해야 게시된다. 실패 출력은 위치와 규칙 이름만이며 값을 반복하지 않는다. 실패를 넘기려고 패턴을 완화하거나 컬럼을 빼지 마라
- 🔴 **`execution_ledger` 는 `execution_ledger_in_effect()` 만** 읽는다(#1175). 교차 소스 중복은 지우지 않고 `superseded_duplicate` 로 표시한다(ROB-1379 `supersede`)
- 🔴 솔트는 repo 와 출력에 들어가지 않는다. 출력 디렉터리도 repo 밖만 허용한다
- KIS·Upbit·Toss 주문 행의 `filled_at` 은 같은 거래일의 in-effect `execution_ledger` 행에서만 온다(evidence-first). 근거 없으면 비운다. DB paper 표의 `filled_at` 은 시뮬레이터 자기 행의 값이며 `execution_ledger` 증거가 아니다. `terminal_outcome=open` 은 "아직 살아 있음"의 증거가 아니라 "종료 기록 없음"이다
- Kiwoom mock 은 이 export 의 account alias/reader 대상이 아니며 `manifest.sources_without_ledger` 가 `kiwoom_mock` 을 표시한다 — `review.kiwoom_mock_order_ledger` 는 dots export 가 읽지 않는다
- **v2 (ROB-1450)**: `schema_version=dots-history-export/v2`. `execution_ledger` 에 파생 `fill_seq`(주문 identity 안의 1-based 순번 — 원장 `fill_seq` 해시 키는 내보내지 않는다)·`fill_seq_null_reason`·`fill_qty_basis`(writer 규칙: websocket·Toss reconciler·Upbit 거래별 행=`incremental`, KIS reconciler·Upbit `fill_seq=0` 집계=`cumulative`, `SEED-*`=`position_seed`)·`incremental_qty`·`is_seed` 를 더한다. 새 표 `account_balance_daily` 는 `paper.paper_daily_snapshots`(+`paper_pending_orders.reserved_krw`)만 원천이고, 🔴 브로커 계좌는 일별 잔고 테이블이 없어 `available=false` 행으로만 나간다 — 값을 만들거나 브로커를 부르지 않는다. leak check 는 정수 7자리 이상과, 읽은/deny 목록의 6자리 이상 숫자 식별자와 같은 숫자 셀을 거부한다. `research/trade_retro` 는 v1·v2 를 읽는다
- **테스트**: `tests/services/dots_history_export/`, `test_quarantine_readers_db.py::test_dots_history_export_drops_the_quarantined_phantom`

### 실거래 회고 (ROB-1439)

dots export 와 공개 일봉만 읽어 실거래의 포지션 수익·진입 유형·체결률·마크아웃·유휴 현금을 재현 가능하게 측정한다. 🔴 연구 전용 — DB·브로커·자격증명·스케줄러 없음, 프로덕션 코드 변경 없음, 정책 권고 없음.

- **패키지·명령**: `research/trade_retro/`(`README.md`), `uv run python -m research.trade_retro.run report ...`(`--check` 는 바이트 비교)
- 🔴 **이 레포는 공개이고 export 는 비공개 거래 데이터다**: 커밋되는 `docs/research/rob-1439-trade-retrospective-2026-11-01.md` 는 비율·건수·마스킹된 종목·계좌만 담는다. 종목·금액·계좌명이 있는 전체판과 행 단위 CSV·export·가격 스냅샷은 레포 밖에만 둔다(`--private-dir` 가 레포 안이면 거부). `tests/research/trade_retro/test_report_public.py` 가 커밋본을 스캔한다
- 🔴 **manifest 불일치면 거부**: export·가격 스냅샷의 해시·크기·행 수·컬럼이 다르거나 목록 밖 파일이 있으면 아무것도 쓰지 않고 종료 코드 3
- **체결은 합집합이다**: `execution_ledger` 와 주문 행 중 큰 수량을 쓴다. 주문 행은 양방향으로 stale 하다(`open` 인데 원장 체결 있음, `filled` 인데 원장 행 없음). 거래일 종가에서 30% 넘게 벗어난 체결은 거래로 세지 않고 opening lot 으로 처리한다
- 🔴 **`superseded_duplicate=false` 만으로 중복이 걸러지지 않는다**: 하루 일찍 찍힌 KIS websocket 행은 다음 날의 동일한 reconciler 행과 날짜 키가 달라 flag 를 통과한다. 이 패키지는 그런 행을 지우고, 그 행을 흡수한 seed 도 같은 수량만큼 줄이며, 주문 수량을 넘는 합계 중 주문 수량과 같은 행이 있으면 그 행만 남긴다. export 의 다른 소비자도 같은 함정을 만난다. 반대로 경제 필드가 같은 행이 곧 중복은 아니다: export 에 `fill_seq` 가 없고 시각이 분 단위로 잘려 한 주문의 별개 체결이 같아 보일 수 있으므로, 합계를 주문 수량과 대조한 뒤 판단한다
- 🔴 **나중 배치의 seed 는 증분이 아니라 전체 보유량이다**: `net_quantity_by_match_key_since` 는 seed 행을 빼고 그 실행의 cutover 이후 체결만 세므로, 2026-09-29 배치 6행은 그 시점 보유량 전체를 담는다. 이 패키지는 해당 종목 보유량을 그 값으로 재설정한다. seed 행을 합산하는 리더는 첫 배치 위에 이 행을 이중으로 더하게 된다
- **테스트**: `tests/research/trade_retro/`

### 회고와 판단 근거 연결 (hk 4187 L6)

`review.trade_retrospectives.decision_id`는 nullable UUID이며, 새 컬럼은 과거 행을
채우지 않는다. 연결 행이 남아 있으면 downgrade는 이 데이터를 잃지 않도록 거부한다.
유일 writer인 `TradeRetrospectiveRepository.upsert`와 MCP
`save_trade_retrospective(decision_id=...)`는 호출자가 제공한 ID만 저장한다. 저장 전
`review.decision_evidence`의 ID가 존재하고 정규화된 심볼·시장·계좌 모드가 회고와
일치하는지 확인한다(시장 별칭은 `app/core/market.py` 규칙, `upbit_live`는 판단 근거의
`upbit`와 대응). crypto 심볼은 `to_upbit_symbol` 규칙으로 비교해 `BTC`와 `KRW-BTC`를
동일 자산으로 본다. 불일치·미존재 ID는 거부한다. ID가 생략되면 correlation ID 등으로
판단을 추론하거나 새 연결을 저장하지 않는다. 기존 연결은 부분 upsert에서 보존되며,
호출자가 명시적으로 null을 보내면 지운다.

### 전략 조정 증거 묶음 (ROB-1458)

ROB-1439 의 정규화 체결·주문·포지션·현금 하한을 그대로 재사용해 물타기(tier 자체 `underwater-d20-v1` 규칙)·손절 반사실·매수 주문 방식·파킹·코인 매도 래더·유휴 현금과, 같은 신호에 다시 돌린 처음부터 짠 규칙 세트(낙폭 포함)를 잰다. 결과는 운영자용 선택지 표다. 🔴 연구 전용 — DB·브로커·자격증명·스케줄러 없음, `app/`·`config/` 변경 없음, 종목·금액 권고 없음.

- **패키지·명령**: `research/strategy_evidence/`, `uv run python -m research.strategy_evidence.run report ...`(`--check` 는 바이트 비교, 입력 manifest 불일치면 종료 코드 3). 파킹 분배금은 `fetch-dividends` 로 만든 별도 해시 스냅샷에서만 읽는다
- 🔴 **커밋본은 비율·건수·마스킹 계좌만**: `docs/research/rob-1458-strategy-evidence-2026-11-02.md`. 계좌명·행 단위 CSV 는 레포 밖 `--private-dir` 에만 둔다(레포 안이면 종료 코드 2). `tests/research/strategy_evidence/test_report_public.py` 가 커밋본을 스캔한다
- 🔴 **in-sample 이다**: 한 창(2026-05-01~11-01)에서 계산한 반사실이라 예측이 아니다. 실험 레지스트리의 look 이 아니며, 표의 행을 채택하려면 그 행의 사전 등록 점검을 따로 돌려야 한다. 선택지 표의 "변경/유지" 문구는 코드에 고정된 판정식으로만 정해진다
- **평균단가**는 브로커 값이 아니라 체결에서 재구성한다(`lots.py`): 매수는 가중평균, 매도는 불변, seed 는 수량·단가 재설정, 원가 불명 보유분이 남은 날은 제외. 임계값은 포함 경계(-8.00% 포함)다
- **태그**: `underwater_support_net` 은 export 에 평문으로 남아 정확한 코호트다. `held_majors_support_net` 은 해시돼 대리 코호트로만 잰다

### 보호 수량 P 규칙 추종 (#943)

운영자 결정(hk doc 8274 §7): P 는 계산값이며 첫 선언 뒤에는 규칙으로만 바뀌고 알림만 간다. 임시 규칙 = P 는 보유 전량.

- **서비스**: `app/services/protected_position_auto_follow.py` — 모든 P 변경은 `ProtectedQuantityService.save`(origin `operator_cli`, actor 고정 owner `MCP_USER_ID`, 락 안 fresh broker 재조회) 경유
- **킬스위치**: `PROTECTED_POSITION_AUTO_FOLLOW_ENABLED` 기본 false — off 면 head·broker 조회·쓰기·알림 0
- **훅 위치**: 원장 커밋 **이후**만 — `ExecutionLedgerReconciler` 커밋(task·script `--commit`), Toss reconcile 부킹 세션 종료 후. dry-run 에서는 호출 안 함. `source=reconciler`·`account_mode=live` 행만(websocket 은 provisional 이라 무시)
- **레버**: `scripts/protected_positions.py auto-reconcile`(기본 preview, `--commit` 필요) + TaskIQ `protected_positions.auto_follow_reconcile` — 🔴 **코드에 스케줄 없음**. desk 가 호스트 systemd timer 로 KR/US 정규장 30분 간격 one-shot CLI 실행(운영자 Q-75, #944 option A). 🔴 timer 는 `--database-url-env NAME` 필수 — `--database-url` 은 수동용(argv 에 비밀 노출). URL 값은 출력·로그 금지, 오류는 변수 이름만
- 🔴 **금지**: 미선언 키 자동 선언, P=0(해제) 재상향, 보유 초과 P, 읽기 경로·send-time guard 에서의 쓰기(`test_auto_follow_writer_is_unreachable_from_read_and_guard_paths` import allowlist 가 강제)
- 🔴 **unobserved (#1061)**: 브로커가 응답했지만 그 키의 보유/매도가능 수량이 판독 불가(Toss `sellable_quantity=None` 등)면 그 키만 `unobserved`(reason `FIELD_unavailable:SYMBOL`) — P·revision 불변, 알림 없음, 레버 exit 1. **held 0 으로 취급 금지**(P 하향·해제 = 위험 방향). 락 안 재조회도 동일(save 롤백). 같은 응답의 다른 Toss 키·미선언 종목은 영향 없음. KIS 리더는 불변(시장 단위 실패)
- **알려진 공백**: Toss 앱 수동 매도는 원장에 안 들어온다 — 레버 실행 전까지 P 가 보유보다 높게 남는다
- **런북**: `docs/runbooks/longterm-lot-protection.md` §Rule-executed P follow · §Desk write CLI

### 기계식 손절과 lot exit plan (ROB-1460)

19. **기계식 손절 (ROB-1460)**: `LOT_EXIT_PLAN_WRITE_ENABLED`·
   `MECHANICAL_LOSS_CUT_SHADOW_ENABLED`·`MECHANICAL_LOSS_CUT_LIVE_ENABLED`·시장/계정
   allowlist 는 기본 off 유지. 스케줄 등록 금지. shadow 경로(`job`·`store`·`positions`·
   `rules`·`gate`·`plans`)는 브로커·주문 모듈을 import 하지 않는다. `loss_cut` 자동승인은
   이 제안에 묶인 결정 행과 스위치 AND 시장 AND 계정, `thresholds_confirmed` 뒤에서만
   풀리며, per-order·daily 캡을 올리거나 건너뛰지 마라. 평단 아래라는 이유만으로
   자르지 말고, 기록된 손절가 이탈·상승 중 제외·stale 가격 불발을 완화하지 마라.

매수 시점에 lot(account_mode + market + symbol)별 손절가를 기록하고, 가격이 실제로 그 손절가 아래로 떨어질 때만 파는 새 자동 매도 부류. 단계는 shadow(기록만)와 live(코드에 있으나 기본 off)다. 🔴 스케줄 등록 없음, 스위치 전부 기본 false.

- **패키지**: `app/services/mechanical_loss_cut/` — `rules`(순수) · `store`(두 테이블의 유일한 writer) · `positions`(DB 전용 읽기) · `plans`(매수 경로 기록) · `job`(평가) · `gate`(live 게이트) · `live`(제안 생성, 주문 경로에 닿는 유일한 모듈)
- **테이블**: `review.lot_exit_plans`(버전 append-only), `review.mechanical_loss_cut_decisions`(UNIQUE `mode,account_mode,market,symbol,trigger_key`). 마이그레이션 `20261102_rob1460_exit_plans`. at_app 은 SELECT·INSERT 만, 트리거가 UPDATE·DELETE·TRUNCATE 를 모든 역할에 거부, downgrade 는 행이 있으면 거부
- **정책**: `config/trading_policy.yaml` `mechanical_loss_cut`(파라미터만, 스위치 없음). 값은 잠정이며 ROB-1458 근거로 정한다. `thresholds_confirmed` 가 false 인 시장은 live 거부
- **CLI/태스크**: `scripts/mechanical_loss_cut.py`, `mechanical_loss_cut.evaluate`(scheduleless)
- **런북**: `docs/runbooks/mechanical-loss-cut.md`. 편차 기록: `docs/contracts/policy-freeze-deviation-20261102-mechanical-loss-cut.md`

**계약**:
- 🔴 **트리거는 가격이다**: 현재성 있는 완결 일봉 종가가 평단·lot 의 기록된 손절가 아래이고, `unrealized_floor_pct` 이하이고, `rising_compare_sessions_ago` 세션 전 종가 하나보다 높지 않으며(연속 상승 횟수가 아니라 단일 비교다), `trigger.family` 조건을 만족해야 한다. 평단 아래이거나 손절가 위인 lot, 손절가 아래여도 상승 중인 lot 은 팔지 않는다. 가격 없음·stale·정지 의심은 절대 발동하지 않는다
- 🔴 **shadow 는 브로커에 닿지 않는다**: `job`·`store`·`positions`·`rules`·`gate`·`plans` 는 브로커·주문 모듈을 import 하지 않는다(`test_shadow_modules_import_no_broker_or_order_path`). `live` 는 스위치 분기 안에서만 로드한다
- 🔴 **`loss_cut_intent` 거부를 푸는 것은 결정 행뿐이다**: 이 제안에 묶인 `mode='live'` 행 + 스위치 AND 시장 AND 계정 + `thresholds_confirmed` + `expanded` + 정규장(분류 시점과 브로커 호출 직전 `ApprovalWindowPreSendGate` 두 번, 사람 승인 경로는 면제). 제안의 strategy 라벨·`source_asof` 는 입력이 아니다. 거부는 사람 카드로 간다. 🔴 per-order·daily 캡을 올리지 말고, 이 경로의 캡은 `max(limit, current) x quantity` 로 잰다. 손실매도 가드와 다른 모든 비기계식 매도는 불변
- 🔴 **trigger 당 1회**: `trigger_key` = 계획 버전 + 손절가 + 구간 번호. 같은 구간의 재발동은 직전 결정 행으로 막고(종가가 손절가 이상으로 돌아와야 구간이 끝난다), 동시 실행은 UNIQUE 가 막는다. 키에 봉 창에서 읽은 날짜를 넣거나 이 UNIQUE 를 약화하지 마라
- 🔴 **제안 없는 trigger 만 다시 시도한다**: 시장 마감·fresh 가격 없음·제안 쓰기 실패처럼 live 행이 없는 trigger 는 다음 실행이 오늘 사실로 다시 판정해 내보낸다. 재시도 대상은 live 가능 상태에서 기록된 최신 shadow 행(`details.live_armed`)뿐이다. 스위치 전에 기록된 trigger 는 나중에 내보내지 않는다. 🔴 제안이 있는데 dispatch 가 실패·예외면 브로커 미전송 증거가 아니므로 다시 dispatch 하지 말고, 다음 실행은 `send_proposal_for_approval` 로 사람 카드만 보낸다
- 파킹 종목은 어느 계좌든 자르지 않고 계획도 만들지 않는다. 미체결 매도·활성 매도 제안·보호 수량 P 는 먼저 뺀다. 읽기 실패는 unknown 이며 자르지 않는다
- 계획 쓰기는 `LOT_EXIT_PLAN_WRITE_ENABLED` 뒤, 브로커 수락 후, fail-open 이다. 매수 경로의 주문 결과를 절대 바꾸지 않는다. `add_verdict` 는 기록일 뿐 매수를 막지 않는다
- 계획 없는 lot 은 정책 기본값으로 `backfilled=true` 계획을 받고 따로 보고된다. live 는 `live_include_backfilled` 없이는 거부한다. 🔴 손절을 명시하지 않은 매수는 계획 없는 보유 lot 에 계획을 쓰지 않고 backfilled 표시도 지우지 못한다(`left_to_backfill`). 손절을 명시한 매수는 보유 포지션을 backfill 로 먼저 기록한 뒤 add 를 쓴다
- 포지션은 `execution_ledger_in_effect()` 의 authoritative 행 FIFO 다. 브로커 앱에서 낸 거래는 안 보이므로, live 는 fresh preview 의 수량·평단으로 다시 확인한다
- **테스트**: `tests/services/mechanical_loss_cut/`

### KIS 체결 대사 run 의 시장 범위 (hk 7902)

`scripts/reconcile_execution_ledger.py --broker kis` 는 `--markets kr|us|kr,us`(기본 `kr,us` = 종전 동작)를 받는다. KR-only run 은 KR 만 조회·부킹하므로 US 조회 오류(예: 2026-11-30 09:45 KST 이후 계속된 "KIS overseas daily order history incomplete")가 그 run 을 실패시키지 못한다. 기본(`kr,us`) run 은 어느 시장이든 조회 오류면 종전대로 실패하고 run 행에 `error_summary` 를 남긴다. `--markets` 는 KIS 전용이다(Upbit 와 함께 주면 거부). `ExecutionLedgerReconciler.run(..., markets=...)` 도 같다.

- **범위 표지**: run 행 `notes`(기존 열, 마이그레이션 없음)에 `markets=kr`·`markets=us`·`markets=kr,us`(정규 순서) 한 토큰을 쓴다. dry-run 행은 `commit disabled; markets=…` 이다. Upbit 행은 `markets=crypto` 다. 표지가 없는 행은 이 변경 이전 run 이므로 **kr 과 us 를 둘 다 덮은 것**으로 센다(정본 `app/services/execution_ledger/run_scope.py`: 파서·SQL 술어가 같은 규칙).
- 🔴 **모든 KIS run reader 는 자기 시장을 덮은 성공 run 만 센다.** KR reader 는 범위에 kr 이 든 run, US reader 는 us 가 든 run. KR-only 성공은 US 를 신선·덮음으로 만들지 않고 그 반대도 같다. 각 reader 의 창·cutoff·90분 규칙은 그대로다. 적용 대상: `kis_lots` KR/US 블록(`ExecutionLedgerRepository.latest_run_per_broker(markets)`), 일일 손실 감시 `_reconcile_fresh`(계좌의 시장), `#1112` KR 매수 잔존 추론(`kr`), KIS US 추론 종료(`us`). 시장을 가리지 않는 표면(`/trading/api/invest/fills` freshness, `data_gaps.execution_ledger_reconcile`)은 `kr` 과 `us` 를 둘 다 덮는 마지막 성공 run 중 **더 오래된 쪽**을 KIS 의 freshness 로 쓴다 — 한 시장만 계속 실패하면 KIS 전체가 stale 로 보인다.
- **Dagu 사본** `deploy/dagu/at-batch2/at-batch2-execution-ledger-reconcile.yaml` 은 KIS 를 `kis-kr`·`kis-us` 두 단계(`--markets kr`/`--markets us`)로 나눈다. `depends`·`continue_on` 이 없어 서로 독립이고 한쪽 실패가 다른 쪽을 건너뛰게 하지 않으며 DAG 는 failed 로 남는다. `EXECUTION_LEDGER_COMMIT_ENABLED` 게이트·Upbit 단계는 그대로다. 등록은 설계 세션이 한다.
- 멱등키·`source` 규칙·원장 커밋 권한(하드룰 16)은 바뀌지 않았다. 해외 일별 주문 이력 페이지 소진 자체의 수정은 이 변경의 범위 밖이다.
- **KIS US 이력 좁히기 (hk 8026)**: 해외 일별 주문 이력 조회가 연속 페이지의 SYDB0050으로 전체 재시작 예산을 소진하면 `KISOverseasHistoryIncompleteError`(`RuntimeError` 하위, 메시지 불변)로 실패한다. `filled_orders_service._fetch_kis_overseas_filled`은 이 타입에만 반응해 창을 열거 가능한 축으로만 좁힌다: 전체 창(기존 호출, 바이트 동일) → KST 일 단위 → 그 날도 실패하면 매도(`01`)·매수(`02`) 단위. 일 단위·방향 단위는 서로소이고 합집합이 창 전체라서 "모든 분할을 완전히 읽었다"가 곧 완전성 증명이다. 종목·주문번호 단위 분할은 종목 집합을 원장에서 열거할 수 없어 완전성을 증명하지 못하므로 쓰지 않는다. 분할 하나라도 불완전하거나 창이 14 KST일을 넘으면 `KISOverseasHistoryUnprovableError`(닫힌 사유 `narrowed_partition_incomplete`·`window_too_wide_to_partition`)로 닫히고 부분 행은 돌려주지 않으며 run 은 기존처럼 실패한다. 멱등키·`source`·원장 쓰기 경로는 바뀌지 않았다. 테스트: `tests/test_kis_us_history_narrowing_hk8026.py`.
- **KIS US 이력 좁히기 계속 — 종목·주문번호 (hk 8059)**: (일, 방향) 분할이 여전히 연속 페이지를 요구하면(SYDB0050, 2026-12-02 12:15 KST `day=20261201 side=01` 실패) 종목 단위, 그래도 다중 페이지인 종목은 주문번호 단위로 좁힌다(`app/services/kis_us_history_narrowing.py`, 호출은 `filled_orders_service._collect_overseas_history` 하나). 종목 집합은 세 출처의 합집합이다: 그 일·방향의 live 주문 원장(`review.live_order_ledger`, broker kis·scope kis_live·market us, KST 일자 ±1일 포함) + 계좌 보유 종목(`fetch_my_us_stocks`, 실행당 1회) + 실패한 분할의 1페이지에 보인 종목(`KISOverseasHistoryIncompleteError.first_page_rows`). 종목 분할은 `PDNO` 하나씩 한 번 읽는다. 종목이 여전히 다중 페이지면 원장이 아는 주문번호마다 hk 7472의 좁은 읽기(`first_page_terminal_match` 로 1페이지의 그 주문 행 하나)를 하고 1페이지에 없거나 모호한 주문은 닫힌다. 🔴 닫힌 실패는 항상 `KISOverseasHistoryUnprovableError(reason=narrowed_partition_incomplete)` 이고 상세가 가장 깊은 분할을 이름으로 댄다(`window= day= side= [symbol= [order=]]`, 또는 `hints_unavailable=<예외>`·`no_symbol_hints`·`symbol=… orders=none`). 부분 행은 돌려주지 않는다. 🔴 알려진 한계: KIS 해외 이력은 주문번호 조회를 지원하지 않아(`ODNO` 무시) 주문번호 읽기도 같은 종목 질의의 1페이지다. 2페이지 이후에만 있고 원장·보유·1페이지 어디에도 없는 외부 주문은 어떤 질의로도 발견할 수 없으므로 완전성은 "알려진 종목·주문에 대해서"만 증명된다. 원장이 아는 주문이 하나도 없는 다중 페이지 종목은 `orders=none` 으로 닫힌다. 정정 후 확인은 `docs/runbooks/execution-ledger-backfill.md` 의 KIS US 백필 절. 테스트: `tests/test_kis_us_history_narrowing_hk8059.py`.
- **테스트**: `tests/services/execution_ledger/test_run_scope.py`(순수·SQL 술어), `test_reconciler.py`(KR-only 성공·기본 실패), `tests/scripts/test_reconcile_execution_ledger_cli.py`, `tests/scripts/test_dagu_execution_ledger_reconcile_dag.py`, reader 별 `tests/services/execution_ledger/test_run_scope_readers_db.py`(CI).

### KIS live KR ledger lots — get_holdings opt-in (#963)

`get_holdings(include_ledger_lots=True)` (default `False`, default output byte-identical — golden test) attaches a read-only `ledger_lots`
block to KIS live KR positions so a live session can use KIS lots and KIS own-open-buy / own-open-sell evidence **without** a KIS broker order read.
The #678 harness denial of `kis_live_get_order_history` is unchanged and is asserted by test; no live.yaml, lane allowlist or robin
allowlist change exists because `get_holdings` is already live-kr core.

- **서비스**: `app/services/execution_ledger/kis_lots.py` — 순수 투영(`build_symbol_block`) + DB 로더(`load_kis_live_kr_lot_blocks`). MCP 레이어는
  `app/mcp_server/tooling/portfolio_ledger_lots.py` 얇은 attach 뿐이다. 브로커 client import·쓰기 없음(AST/소스 가드 테스트).
- **lots**: authoritative 행(`reconciler`/`manual_import`)만의 FIFO 잔여 lot, `cost_method="fifo_remaining_lots_from_ledger"` — **브로커 이동평균 평균단가가 아니다.**
  `websocket` 행은 provisional 이라 lot 에 절대 세지 않는다. authoritative 행이 같은 주문을 덮지 않는 websocket 행만 `provisional_rows_excluded` 에 나열되고, 덮인 중복 행은
  나열 없이 `diagnostics.superseded_websocket_duplicates` 로만 센다.
- **freshness / unknown**: 마지막 성공 non-dry-run KIS reconcile 중 **KR 을 덮은 run** 의 `finished_at` 이 90분 이내여야 `fresh`(시장별 규칙은 아래 "KIS 체결 대사 run 의 시장 범위"; US-only run 은 KR 을 신선하게 만들지 않는다). `ledger_state` 는 fresh AND authoritative 행 존재 AND 역매도 없음
  AND 원장 순수량 == 같은 응답의 브로커 수량일 때만 `known`. 그 외는 `unknown` + `unknown_reasons`, `lots=null` — **빈 리스트로 표현하지 않는다.**
  브로커 수량 교차검증은 **모든 심볼에** 적용된다 — 같은 fill 이 reconciler 행과 websocket 행(다른 `fill_seq`, #935 Part B)으로 함께 있으면 websocket 행은 주문 단위로 supersede 되어
  이중 계상되지 않고, websocket 행으로**만** 존재하는 fill 은 lot 수를 줄이는 대신 `quantity_mismatch_with_reference`(+ 진단용 `provisional_rows_pending_reconcile`) 로 `unknown` 이 된다.
  websocket 행은 어떤 lot/net 합에도 들어가지 않는다(합산은 진단 `provisional_net_quantity` 뿐). 재현 fixture: `test_kis_lots.py`·`test_kis_lots_db.py` 의 `test_935_*`.
- **open_buy_evidence (S2/S3)**: 당일(KST) `review.kis_live_order_ledger` 비터미널 buy 행(S2), 당일 buy 체결 중 주문 완료가 원장으로 증명되지 않은 것(S3)이 있거나 증거가
  unknown(stale·읽기 실패)이면 `blocking=true`. 전일 이전 비터미널 행은 `presumed_dead_prior_day_buys` 로 보고만 한다(KRX/NXT day order 는 거래일을 넘기지 못한다는 가정).
- **same_day_sell_evidence**: 당일(KST) 매도 체결(authoritative + authoritative 가 덮지 않는 provisional websocket 행, `provisional` 플래그)이 있거나 reconcile 이 stale/없으면 `blocking=true`.
  strategy-lab 판정(hk #963 comment 796/798): 보이는 반대방향 신호가 하나라도 있으면 그날 미배치, 없으면 caveat `kis_same_day_sell_chain_unverified` 부착. 오늘 이후 날짜로 찍힌 행(writer 시계 skew)은
  fail-closed 로 '오늘'로 취급한다(`open_buy_evidence`·`same_day_sell_evidence` 공통).
- **매도측 증거 (task #1087, #1044 운영자 Q-107=A)** — 같은 블록에 DB-only 로 추가되며 KIS 호출·circuit breaker 접촉·신규 도구·LIVE_ALLOWED_TOOLS 변경이 없다.
  - **open_sell_evidence**: `open_buy_evidence` 의 매도 쌍둥이. 당일(KST) `review.kis_live_order_ledger` 비터미널 **sell** 행이면 `own_nonterminal_sell_order_today`,
    당일 매도 체결(authoritative + authoritative 가 덮지 않는 provisional websocket 행) 중 주문 완료가 원장으로 증명되지 않은 것이면 `same_day_sell_fill_order_not_proven_complete`,
    reconcile 없음·90분 초과 stale·주문원장 읽기 실패면 `open_sell_evidence_unknown` — 모두 `blocking=true`. `state` 는 `known|unknown`, `scope="orders_known_to_auto_trader_only"`,
    `external_orders_verifiable=false`. 전일 이전 비터미널 매도는 `presumed_dead_prior_day_sells` 로 보고만 한다. `own_open_sell_order_quantity` 는 당일 비터미널 자기 매도의
    **주문 수량**(미체결 잔량이 아님 — 보수적) 합이며 unknown 이면 `null`.
  - **same_day_buy_evidence**: `same_day_sell_evidence` 의 매수 쌍둥이. 당일(KST) 매수 체결(opening seed=`manual_import` 이면서 `SEED-*` 주문번호인 행만 제외 — 그 밖의 `manual_import` 는 실제 체결로 센다, provisional 포함·`provisional` 플래그)이 있으면
    `same_day_buy_fill_in_ledger`, reconcile stale/없음이면 `same_day_buy_evidence_unknown` — 매도의 same-day chain / wash 판정용 반대방향 시야.
  - **sellable_by_ledger** (+ `sellable_by_ledger_basis`): `ledger_state=known`(fresh·브로커 수량과 순수량 일치) **AND** `open_sell_evidence.state=known` **AND** 모든 당일 자기
    비터미널 매도에 수량이 있을 때만 `원장 순수량 − own_open_sell_order_quantity` 를 `[0, 브로커 수량]` 으로 clamp 한 값, 그 외는 `null` + `unknown_reasons`
    (`ledger_state_unknown`/`open_sell_evidence_unknown`/`own_open_sell_quantity_unknown`). provisional websocket 행은 절대 이 수량에 들어가지 않는다.
    🔴 이 값은 **상한이지 허가가 아니다** — 게이트는 `open_sell_evidence`·`same_day_buy_evidence` 둘 다 non-blocking.
  - 당일 증거 4종(`open_buy_evidence` S3·`same_day_sell_evidence`·`open_sell_evidence`·`same_day_buy_evidence`) 모두 `SEED-*` 가 아닌 `manual_import` 행을
    실제 체결로 센다(#1087 에서 #963 두 뷰도 함께 교정 — blocking 을 더할 뿐 줄이지 않는다).
  - 후속 운영자 프롬프트 PR 이 쓸 caveat 이름: `kis_external_open_orders_unverified`(auto_trader 밖 미체결 매도 불가시), `kis_same_day_buy_chain_unverified`
    (auto_trader 밖 당일 매수는 체결 전까지 불가시). 이 PR 은 프롬프트·`live/CLAUDE.md` 를 바꾸지 않는다.
- 🔴 **`external_orders_verifiable` 는 항상 `false`**: KIS 앱/HTS 등 auto_trader 밖에서 낸 **미체결** 주문은 어떤 DB 읽기로도 보이지 않는다. 이 블록의 통과는
  "부재 증명"이 아니라 "auto_trader 가 아는 범위에 미체결 없음"이다. 운영자 승인 Q-81(#964)=A: 그 잔여는 caveat `kis_external_open_orders_unverified` 로 기록한다.
- **실패 격리**: 블록의 어떤 실패도 `get_holdings` 를 실패시키지 않는다 — 포지션마다 `ledger_state="unknown"`, `unknown_reasons=["ledger_read_failed"]`.
- **테스트**: `tests/services/execution_ledger/test_kis_lots.py`(순수), `test_kis_lots_db.py`(테스트 DB), `tests/mcp_server/test_get_holdings_ledger_lots.py`(golden·opt-in·격리),
  `test_get_holdings_ledger_lots_permissions.py`(권한 무변경·#678), #1087 매도측: `test_kis_lots_sell_evidence.py`(순수·90분 경계·KST 자정·clamp),
  `test_kis_lots_sell_evidence_db.py`(테스트 DB·KIS client/HTTP 트랩으로 무호출 단언·get_holdings end-to-end).
- **KIS live US 확장 (task #1173, 운영자 10-01)**: 같은 블록을 KIS live **US** 포지션(`market="us"`, `equity_us`)에도 붙인다 — `load_kis_live_us_lot_blocks` +
  `build_symbol_block(market="us")`. KR 블록은 바이트 동일(`test_kis_lots_us.py` 의 pre-change golden `kis_lots_kr_blocks_golden.json`), 기본 출력도 불변.
  - fill: `broker=kis`·`account_mode=live`·`instrument_type=equity_us`·`currency=USD`. authoritative 행의 venue 가 정확히 `NASD`/`NYSE`/`AMEX`(KIS 해외 주문 거래소 코드, 대소문자·공백만 정규화)가
    아니면(`NASDAQ`·`NAS`·`krx`·빈값 …) 세지 않고 블록을 `unknown`(`unrecognized_us_venue_rows`)으로 만든다 — 조용히 거르지 않는다. 심볼은 holdings 의 DB dot-format 키로
    `app/core/symbol.py` 변환(`BRK/B`·`BRK-B` → `BRK.B`)을 거쳐 맞춘다.
  - 자기 주문: `review.live_order_ledger`(`broker=kis`·`account_scope=kis_live`·`market=us`, ROB-407) + `review.kis_live_order_ledger` 의 `equity_us` 행(계약상 없어야 하지만 있으면 차단에 쓴다).
    증거 키 이름(`kis_live_order_ledger_open_*`)은 KR 과 동일하게 유지하고 출처는 `order_ledger_sources` 로 밝힌다.
  - 🔴 "당일" = **US 거래일**: 20:00 America/New_York(애프터 마감, DST 반영)에 넘어간다 — KST 자정 이후에도 그 US 거래일의 주문·체결은 차단한다. KIS 주간거래(10:00 KST = 전일 20:00/21:00 ET) 주문은 다음 US 거래일 소속.
  - freshness 는 **US 를 덮은** 마지막 성공 KIS reconcile run 으로 정한다(KR-only run 은 US 를 신선하게 만들지 않는다; "KIS 체결 대사 run 의 시장 범위" 참조). 브로커 수량 불일치는 항상 `unknown`. `external_orders_verifiable=false`·`scope` 문구 동일.
  - 격리 행(#1175)은 어느 뷰에도 안 들어간다(`execution_ledger_in_effect()`, `test_quarantine_readers_db::test_us_lots_drop_the_quarantined_row` 가 filter-dropped 뮤턴트까지 증명).
    아직 격리 안 된 접수통지 팬텀은 `websocket` 행이라 lot·순수량·수량대조·`sellable_by_ledger` 에 절대 안 들어가고, 당일 증거에서는 차단을 더할 뿐 줄이지 않는다.
  - 🔴 websocket 행의 supersede(authoritative 행이 같은 주문을 덮음)는 US 에서 **같은 US 거래일**일 때만 성립한다 — KIS 주문번호는 날짜를 넘어 재사용되므로
    과거 주문이 오늘 체결을 증거 뷰에서 지우지 못한다(tester r1 F1). 🔴 심볼 귀속은 **Python `_us_symbol_key`(`to_db_symbol(s.strip()).upper()`) 하나**로만 한다 — SQL 은 심볼을 비교·정규화·필터하지 않고(broker·mode·instrument_type·currency·격리·주문 원장 7일 창만), 읽은 행을 Python 에서 귀속한다. SQL 재구현이 혼합 구분자(r3 F3)·유니코드 대소문자(`ß`→`SS`, r4 B1)·유니코드 공백 패딩(r4 B2)에서 세 번 갈라졌기 때문이며, 정적 가드(`test_kis_lots_us_mutants.py`)가 로더의 SQL 심볼 표현을 금지한다. 체결 읽기는 FIFO 상 날짜 창이 없어 in-effect KIS live US 체결 전량을 읽는다. KR 키는 변경 전 그대로(golden 고정)이며 같은 잠재 문제는 별건 후속이다.
  - 🔴 US 블록은 **브로커 포지션마다 하나**다 — 로더가 포지션 순서의 리스트를 돌려주고 attach 가 인덱스로 붙인다(심볼 키 조회 금지). 정규화 키가 같은 포지션이 2개 이상이면(`BRK/B`·`BRK.B`) **전부** `unknown`(`duplicate_positions_for_symbol`)이고 known 은 붙지 않는다(tester r5 B3, 마지막 쓰기 승리 금지).
    **KR(hk 1295)**: 같은 충돌 판정을 공유 헬퍼 `_position_key_counts` 로 한다 — `_kr_symbol_key`(strip+upper 만; KR 포지션 심볼은 구분자 정규화를 거치지 않으므로 `to_db_symbol` 적용 금지)가 같은 포지션 2개 이상은 **전부** `unknown`(`duplicate_positions_for_symbol`, `lots=None`). KR 결과 계약은 심볼 키 dict 유지(attach 룩업 불변)이고 충돌 키 아래 슬롯이 그 unknown 블록을 담는다 — last-write-wins 로 known 이 번지지 않는다.
  - KR·US 는 별도 세션으로 읽어 한 시장 실패가 다른 시장 블록을 깎지 않는다. summary 는 `scope="kis_live_kr_us_positions"`·`positions_covered_by_market`, 비-live 라우팅은 `reason="kis_live_only"`.
  - 🔴 #678 `kis_live_get_order_history` 차단·harness deny 불변. us-open-trade 프롬프트 문장은 운영자 PR 별건.
  - **테스트**: `test_kis_lots_us.py`(순수·US 거래일·venue·팬텀·KR golden), `test_kis_lots_us_db.py`(테스트 DB·KIS/HTTP 트랩·get_holdings KR+US end-to-end),
    `test_kis_lots_us_mutants.py`(디스크에서 센 US 가드 12곳의 assertion-RED 뮤턴트).

### KIS 국내 선물 모의 주문 경로 (hk 5946, 선물 T3)

   hk 5946의 명시 운영자 결정(2026-11-21, `decision-request/2026-11-21/at-futures-expansion` Q1–Q12 및 `decision-request/2026-11-21/at-futures-t3-values`)은 KIS 국내 선물 **모의(주간)** 주문의 place/cancel 경로만 예외로 허용한다 — 미니 KOSPI200 선물 한정, 지정가·1계약·동시 1포지션, 기본 off `KIS_FUTURES_MOCK_ENABLED`(정확히 `"true"`) AND 호출별 confirm 이중 게이트, 어떤 CLI·env 로도 올릴 수 없는 잠금 상수(계약 명목 50,000,000 KRW·일일 손실 한도 1,000,000 KRW·방향 인식 가드 0.02)다. 기존 상한과 기존 손실매도 가드는 바뀌지 않고, 옵션·야간 세션·실계좌·일반 KOSPI200 선물·자동 롤오버·스케줄러는 허용되지 않는다(실계좌는 새 결정이 필요하다).

설계 `docs/design/5939-futures-model.md`, 운영자 결정 `decision-request/2026-11-21/at-futures-expansion`(Q1–Q12)·`decision-request/2026-11-21/at-futures-t3-values`. 하드룰 4 예외는 이 절에 있다. **KIS 모의(주간) 미니 KOSPI200 선물의 place/cancel 만**. 🔴 MCP 도구·스케줄러·옵션·야간·실계좌·일반 KOSPI200 선물·자동 롤오버·시장가는 없다. 런북 `docs/runbooks/kis-futures-mock-order.md`.

- **표면**: `app/services/kis_futures_mock/`(`constants`·`session_calendar`·`rules`(순수)·`attribution`·`ledger_service`·`place`) + 전송기 `app/services/brokers/kis/futures_orders.py`(`KISClient` 를 감싼다 — `KISClient` 에 `futures_*` 메서드를 더하지 않으므로 T1 읽기 view 의 허용 목록·메서드 집합 대조 테스트가 그대로다) + 수동 CLI `scripts/kis_futures_mock_order.py`(`place`/`cancel`, 미리보기 기본, `--confirm` 이 한 건을 보낸다, 수량·상한 인자 없음). `futures_orders`/`FuturesOrders` 를 부르는 곳은 이 레인뿐이다(`tests/services/kis_futures_mock/test_futures_mock_boundary.py`).
- **게이트**: `KIS_FUTURES_MOCK_ENABLED` 정확히 `"true"`(기본 off) AND 호출별 `--confirm`. 읽기(마스터·잔고)는 T1 의 `KIS_FUTURES_READ_ENABLED` 와 `KIS_FUTURES_MOCK_ACCOUNT_NO`(선물옵션 계좌 8자리, 상품코드 `03` 고정)를 쓴다. 호스트는 정확히 `https://openapivts.koreainvestment.com:29443`·모의 클라이언트·8자리 숫자 계좌일 때만 진행하고, 어긋나면 예약 전에 거부한다. TR 은 모의 주간 `VTTO1101U`(주문)·`VTTO1103U`(취소)뿐이다.
- 🔴 **자격증명·토큰 네임스페이스 (hk 6022)**: 이 경로의 KIS 클라이언트(`KISClient(is_mock=True, futures_mock=True)`)는 선물옵션 계좌 전용 `KIS_FUTURES_MOCK_APP_KEY`·`KIS_FUTURES_MOCK_APP_SECRET` 만 읽고 토큰은 `kis_futures_mock:<host>:<appkey fp16>` 네임스페이스에만 쓴다(`get_kis_futures_mock_token_manager`). 주식 모의(`KIS_MOCK_*`·`kis_mock:*`)·실계좌 자격증명으로 대체하지 않고, 주식 모의 경로는 선물 키·네임스페이스를 건드리지 않는다. 키가 하나라도 없으면 네트워크·토큰 조회 전에 `futures_mock_credentials_missing` 으로 거부하고 env 이름만 보고한다. gatewayd 발급 provider 목록에 선물 모의는 없어서 이 네임스페이스는 self-issue 다(`BROKER_TOKEN_ISSUANCE_MODE=gatewayd` 여도 gatewayd 를 부르지 않는다). `cache_only` 는 여전히 발급 없이 캐시 미스 거부다.
- 🔴 **잠금 상수**(`constants.LOCKED_LIMITS`, env·CLI·인자로 바꿀 수 없다): 1계약·동시 1포지션·계약 명목 50,000,000 KRW(`가격 × 50,000 × 수량`)·일일 손실 한도 1,000,000 KRW·방향 인식 가드 `g=0.02`·지정가만·야간 없음·옵션 없음·자동 롤오버 없음. `assert_limits_locked` 가 파이프라인 시작 시 독립 리터럴과 대조하고, DB CHECK 가 1계약·명목·지정가·닫힌 상품을 반복한다(올리려면 새 운영자 결정 + 상수 + 마이그레이션). 기존 `kis_mock` 상한과 기존 손실매도 가드는 바뀌지 않았다.
- **닫힌 상품 집합**: 미니 KOSPI200 선물 하나(`MF200`, 승수 50,000, 호가 0.02pt, 틱 가치 1,000원 — [KRX 상품명세](https://open.krx.co.kr/contents/OPN/01/01040204/OPN01040204.jsp) 2026-11-21 확인). 네트워크 전에 단축코드 형식(`A05` + 연도 끝자리 + 월 2자리)으로 거르고, 그 뒤 종목마스터(`fo_idx_code_mts.mst`, T1 `futures_master`)의 행(상품종류 `B`, 이름 `미니F YYYYMM`, 기초자산 `KOSPI200`)으로 확정한다 — 결제월은 연도 문자 규칙을 추측하지 않고 마스터 이름에서만 얻는다. DB 심볼은 `MF200.YYMM`(`app/core/symbol.py` 의 `to_futures_contract_symbol`/`parse_futures_contract_symbol`).
- **송신 순서**(확정 경로): 잠금 상수 → 형태·닫힌 상품 → env 게이트 → 호스트·계좌 → **귀속 확정**(strategy 필수, placeholder 금지 — 정의는 `kis_mock_attribution` 하나) → 마스터로 계약 확정 → **귀속 신호 행 커밋**(`review.kis_futures_mock_signal_ledger`, 실패하면 전송 없음) → 세션·포지션·일일 손실·명목·가드 판정(`rules.decide`) → **`order_send_intents` 예약 커밋**(자기 scope `kis_futures_mock`, 같은 키는 UNIQUE 위반 → 전송 없음) → 전송 직전 세션 재확인 → POST **한 번**(`retry_request_errors=False`·`max_retries_override=0`). 거부는 전부 전송 0건이고, 예약은 **송신하지 않았음이 증명된 경우에만** 풀린다(`FuturesPreDispatchError`: env·호스트·계좌·토큰·서킷·분산 게이트·pre-send 신선도). 그 밖의 모든 예외는 `uncertain` 이고 예약을 유지하며 다시 보내지 않는다.
- **응답 분류**: 주문·취소 전송기가 실제 HTTP 2xx 상태를 확인한 JSON 객체만 아래 분류에 사용한다. 5xx를 포함한 비 2xx, 상태 누락, 판독 불가 본문은 `uncertain`으로 예약을 유지하고 재전송하지 않는다. `rt_cd=="0"` 이고 안전한 `ODNO` 가 있을 때만 `accepted`(주문번호 증명), `rt_cd` 가 `1`–`9` 한 자리이고 **문자열** `msg_cd` 가 있고 **응답에 주문번호가 전혀 없을 때만**(`output` 이 없음·빈 값이거나 `ODNO` 가 없음·빈 문자열) `rejected`, 그 밖(주문번호 없는 ACK·실패 코드와 함께 온 `ODNO`(형식·타입이 틀린 값 포함)·판독 불가한 `output`·공백이나 여러 자리 `rt_cd`·판독 불가·예외)은 `uncertain`. 숫자 `msg_cd`(hk 6752): JSON 정수는 **거절 증거가 아니다**(`uncertain`). 8자리 JSON 정수는 원장 `response_code` 기록과 읽기 진단에서만 8자리 문자열과 같은 코드로 읽고(`futures_read.protocol_msg_cd`), 다른 자릿수의 정수·bool·실수는 코드가 아니다. 숫자 코드만으로 `accepted` 가 되지 않는다. **`accepted` 는 체결이 아니다.** 원장 쓰기가 브로커 응답 뒤에 실패해도 예외를 올려 재시도를 부르지 않고 `ledger_recorded=false`·`reconcile_required` 로 드러낸다.
- **원장**(`review.kis_futures_mock_order_ledger`·`..._signal_ledger`, 마이그레이션 `20261121_hk5946_futures_mock`, 추가형): 유일 writer 는 `FuturesMockOrderLedgerService`/`attribution`(AST 테스트). 🔴 `execution_ledger` 에 쓰지 않는다(CHECK 확장 금지, 설계 §4). T3 는 `accepted`/`rejected`/`uncertain` 주문 행만 쓰고 체결·정산 열(`filled_qty`·`avg_fill_price`·`fee`·`realized_pnl_krw`·`reconciled_at`)은 nullable 로 T4/T5 가 쓴다. 같은 `client_order_id`(결정적 `kfm-<sha20>`, 거래일·내용·rung)의 재기록은 첫 행을 돌려주고 내용이 다르면 충돌이다. 취소 키는 원주문에서 결정(`kfmc-…`)되어 원주문당 취소는 한 번이다.
- **세션·달력**(Q7·Q12): XKRX 주식 달력을 쓰지 않는다. `session_calendar.KNOWN_RANGE` 밖은 `calendar_unknown`, 범위 안의 비세션은 `calendar_closed`, 주간 08:45–15:45(최종거래일 15:20, 최종거래일 = 결제월 둘째 목요일·휴장이면 앞당김 — KRX 명세) 밖은 `session_closed`. 최종거래일에는 신규 진입을 거부하고 청산만 허용하며 그 뒤는 `contract_expired`. 🔴 시드 범위(2026-11-23~2026-12-30)는 작성자가 공휴일(12-25)만 반영했고 **KRX 공지로 확인하지 않았다** — 범위를 넓히거나 고칠 때는 KRX 공지로 이 파일을 PR 로 수정한다.
- **방향 인식 가드**(설계 §6): 신규 진입은 가드 대상이 아니다. 청산은 브로커 잔고(`inquire-balance`)의 같은 종목 포지션 방향으로 판정한다 — 롱 청산 매도가 `진입가×(1−0.02)` 미만이거나 숏 청산 매수가 `진입가×(1+0.02)` 초과면 `requires_human_card`, 진입가·방향·포지션이 미상이면 `entry_price_unverified`/`position_ambiguous`(면제가 아니라 거부). 잔고 읽기가 실패하거나 행이 판독 불가면 `positions_unverified` 로 거부한다. 같은 방향 추가·다른 종목 보유는 `max_open_positions_exceeded`.
- **일일 손실**: 신규 진입만 막는다. 당일(KST) place 행 중 정산 증거(`realized_pnl_krw`)가 없는 `accepted`/`pending`/`partial`/`filled`/`uncertain`/… 가 있으면 `unverified` → `daily_loss_unverified`, 확정 손실 합계가 1,000,000 KRW 이상이면 `daily_loss_halt`. 🔴 아래 대사가 `realized_pnl_krw` 를 쓰기 전에는 체결된 왕복이 있는 날의 이후 진입이 막힌다(보수적 의도). 청산은 이 한도에 막히지 않는다.
- **알려진 미검증(운영자 스모크가 확인)**: ① 마스터 단축코드(`A05612`)가 주문 TR 의 `SHTN_PDNO` 로 받아들여지는지(공식 샘플 예시는 `101W09`) ② 잔고 `output1` 의 방향·진입가 필드(`sll_buy_dvsn_name`/`ccld_avg_unpr1`) 의미 ③ 취소 TR 의 호가유형·주문구분 값 ④ 모의 응답의 `rt_cd`/`msg_cd`/`ODNO` 형태. 어느 것이든 어긋나면 로컬 거부 또는 `rejected`/`uncertain` 으로 끝나고 재전송은 없다.
- **대사 (T5, hk 6734·6752)**: 수동 `scripts/kis_futures_mock_order.py reconcile [--day YYYY-MM-DD] [--commit]`. 기본은 미리보기이고 `--commit` 은 `KIS_FUTURES_MOCK_ENABLED` 가 필요하다. 읽기는 모의 TR `VTTO5201R` 하나(`KIS_FUTURES_READ_ENABLED`, 모의 호스트·계좌 확인)다. 쓰기는 `FuturesMockOrderLedgerService.reconcile_day` 한 트랜잭션이며 주문을 보내거나 정정·취소하지 않는다. 주문 대조 키는 (거래일, 정규화 주문번호)이고(달력에 없는 `ord_dt` 는 판독 불가 — 대상 구간 밖이라고 제외하지 않고 막는다), 주문 하나의 행이 정확히 하나이며 심볼·방향·수량·체결/잔량이 맞을 때만 증거다.
  - **왕복 짝**: `realized_pnl_krw` 는 청산 행에 `(청산가 − 진입가)`(숏은 반대) × 50,000 × 수량, 진입 행에 0 을 **함께** 쓴다. 짝이 없는 체결 진입은 `filled` + 손익 NULL 로 남아 그 거래일은 `unverified` 다(`_UNSETTLED_STATUSES` 의 `filled`).
  - **하루 여러 왕복**: 손익이 이미 기록된 행은 짝 후보에서 빠진다. 남은 체결이 진입 1 + 청산 1(반대 방향, 진입이 청산보다 먼저 전송)일 때만 짝이다. 두 왕복을 대사 전에 한꺼번에 쌓았거나 청산이 둘 체결됐으면 아무것도 짝짓지 않는다.
  - 🔴 **체결 시각 정렬은 REST 로 충족할 수 없다**: `VTTO5201R` output1 에는 주문 시각 `ord_tmd` 뿐이고 체결 시각이 없다(체결 목록 `CTFO5139R` 은 실전 전용). `ord_tmd` 는 체결 순서가 아니라 **전송 순서의 하한 조건**으로만 쓴다 — 레인은 잔고가 없을 때만 진입을, 반대 포지션이 있을 때만 청산을 보낸다. 이 게이트가 체결 순서를 강제하지 못하는 경우는 기록하지 않는다(fail-closed). 체결 통보(`H0IFCNI9` `stck_cntg_hour`) 수집은 hk 7220 이다.
  - **무체결 이력 행**: `tot_ccld_qty == 0`·체결가 없음(또는 0) **그리고** 더 체결될 수 없음(`qty == 0` 또는 `rjct_qty == ord_qty`)이 읽히는 행은 청산 부기를 막지 않는다(자기 취소 확인 행·거절·만료, 원장의 `accepted`/`pending` 원주문 포함 — 그 원장 행의 상태는 바꾸지 않아 그날 `unverified` 는 남는다). 살아 있는 주문(잔량), 판독 불가, 중복 행, 체결 수량이 있는 우리 밖의 행, `uncertain`/`anomaly`/`requires_manual_review`/`partial` 원장 행은 계속 막는다.
  - **다른 계약의 행**: 이력 행은 `pdno` 가 앞뒤 공백을 뗀 뒤 파생 단축코드 형식(`[0-9A-Z]{6,9}`)이고 대상과 다를 때만 다른 계약으로 보고 제외한다. 공백·형식 밖·비문자 `pdno` 는 어느 계약인지 모르므로 막는 쪽이며, 공백이 붙은 대상 코드는 대상 계약이다. 부기 증거의 심볼 일치는 정확 일치 그대로다.
  - **이월 포지션**: 거래일의 미부기 체결이 청산 하나뿐이면 같은 계약의 이전 거래일 **미짝 체결 진입이 정확히 하나**(반대 방향)일 때만 그 진입가로 부기하고, 두 거래일의 행을 한 트랜잭션에 쓴다(진입 행 손익 0, 손익은 청산 거래일에 계상, 일일 정산가는 쓰지 않는다). CLI 는 **거래일 이력을 먼저** 읽어 그날 주문을 판정한다(실패하면 아무것도 부기하지 않는다). 그 계획에서 후보 진입이 있는 청산이 남을 때만 진입일부터의 확장 이력을 따로 읽는다. 확장 조회가 실패하면(100쪽 한도 포함) 이월 청산만 `entry_fill_unverified` 로 두고 같은 날 판정은 그대로 부기하며 결과에 `carry_history_unavailable`(예외 클래스명)을 싣는다. 두 증거는 섞지 않고, 확장 이력은 그 청산 행을 거래일 증거와 같은 체결로 다시 보여야 한다. commit 은 두 조회가 끝난 뒤 선물 모의 대사 전용 transaction advisory lock 을 **첫 행 잠금 전에** 잡고(거래일이 달라도 한 번에 하나) 잠근 행으로 다시 판정한다. 그 구간에서 설명되지 않는 체결·살아 있는 주문·판독 불가 행, 미부기·미해결 원장 주문, 진입 행의 이력 부재·불일치가 하나라도 있으면 기록하지 않는다. 진입일 자체가 대사되지 않았으면 `--day <진입일>` 을 먼저 돌린다.
  - 🔴 **이월 청산일은 `unverified` 로 남는다**: 이월 손익은 이전 거래일의 가격 변동을 포함하고 일일 정산가가 없어 당일 손실을 알 수 없다. 청산 행에 `reason="carried_close"` 를 쓰고, `daily_loss_state` 는 그 거래일의 신규 진입을 `daily_loss_unverified` 로 거부한다(이월 이익이 당일 손실을 상계해 게이트를 열지 못한다). 다음 거래일에는 영향이 없다. 이 규칙을 완화하려면 정산가 증거나 새 결정이 필요하다.
  - **알려진 한계**: 같은 계약의 오래된 미짝 진입이 둘 이상이거나 구간에 외부(HTS) 거래가 있으면 `entry_fill_unverified` 로 남고 수동 확인이 필요하다. 모의 응답의 취소·만료·거절 행 형태와 여러 거래일 조회는 실데이터로 확인되지 않았다.
- **범위 밖**: 체결 통보 수집(T4, hk 7220)·야간·옵션·실계좌·해외선물. 스케줄러 등록 없음.
- **테스트**: `tests/services/kis_futures_mock/` — 순수 규칙·파이프라인(전송 0건 단언)·어댑터·정적 경계·스키마 정적 검사·대사(로컬), `test_futures_mock_ledger_db.py`(CI: 예약·원장 writer·귀속 신호·CHECK 거부·이월 대사 왕복).

### KIS WebSocket Mock Smoke (ROB-104)

`scripts/kis_websocket_mock_smoke.py` — KIS 모의 WebSocket 핸드셰이크 검증 (주문/체결/Redis publish 없음).

- **CLI**: `uv run python -m scripts.kis_websocket_mock_smoke`
- **런북**: `docs/runbooks/kis-websocket-mock-smoke.md`
- **이벤트 태깅**: `app/services/kis_websocket_internal/events.py::build_lifecycle_event` (ROB-100 `OrderLifecycleEvent`)

### KIS mock dispatch evidence (ROB-1263)

**hk 3741 운영자 결정** (`hk:doc decision/2026-11-09/kis-mock-like-live`):
일반 KR mock place/cancel 은 아래 coordinated route 또는 writer lease 를
요구하지 않는다. 제공된 place `idempotency_key` 는 KR/US 모두 `kis_mock` 범위에
전송 전 커밋하고, mirror 는 기존 correlation 예약도 유지한다. 전송 결과가 불명확하면
예약을 보존하고 재전송하지 않는다. 사전 미전송이 증명되었을 때만 해당 행 id 로
해제한다. 기존 coordinator/evidence/E3/position-proof 모듈과 기존 claim 의 복구
계약은 유지하지만, 이 일반 경로의 전송을 coordinated evidence 로 표시하지 않는다.
mock client·VTS host·자격증명 namespace 검사는 전송 전에 유지하며 live 분기는 불변이다.
전용 MCP `kis_mock_place_order`/`kis_mock_cancel_order`/`kis_mock_modify_order` 는
`dry_run=True`에서 읽기 전용 미리보기를 반환한다. `dry_run=False`에서
`confirm=True`가 없으면 네트워크·DB 쓰기 전에 거부한다. KR mock 정정 실행은
가격·수량 모두 `kis_mock_modify_unavailable`로 거부하며 hk 3745에서 다룬다.
전용·공용 MCP 모의 취소/정정은 KIS 외 시장을 `kis_mock_non_kis_market`으로
브로커 호출·DB 쓰기 전에 거부한다.
공용 MCP place/cancel/modify 의 KR mock 요청은 `kis_mock_use_dedicated_tool` 로
해당 전용 도구를 안내한다. 공개 KR/US mock place는 live와 같은 내용·거래일·
`rung` 파생 키를 전송 전에 예약하므로 같은 날 동일 내용·`rung`의 재주문은 차단한다.
KR 전용 place에도 선택적 `rung`이 있다. 서로 다른 `rung`은 서로 다른 귀속 신호를
기록하며 `rung`이 없으면 기존 귀속 ID를 쓴다. 내부 impl 호출자의 키와 live 경로는 유지한다.
호출자가 `client_order_id` 를 주지 않은 KR mock edge 명령은 귀속 `correlation_id` 와
정규화 주문 내용 및 `rung`으로 안정적인 명령 ID를 만든다. 같은 귀속·내용·`rung`의
재시도는 날짜가 바뀌어도 같은 ID이고, 서로 다른 귀속이나 내용·`rung`은 다른 ID다.
명시 ID는 변경하지 않는다.

KR mock only: `kis_mock_runner/evidence_store.py` provides durable lineage,
dispatch evidence and restart uncertainty ports in two new append-only tables
(migration `20261102_rob1263_kis_evidence`, design-session-applied). All seven native
kinds use `(lineage, kind, broker evidence key)` idempotency. Recovery binds only
exact attributed ODNO; missing/unknown evidence retains claims. Release requires
committed terminal reconciliation plus the existing common AND gate and exact
claim owner. `KIS_MOCK_PHYSICAL_ACCOUNT_FINGERPRINT` is optional fingerprint-only
configuration consumed by the approved route installer; alone it changes only
`kr.kis.mock` identity. Optional `KIS_MOCK_E3_ACTIVATION_ENABLED` defaults false;
exact true plus matching mock identity supplies the operator-approved single-run
E3 policy/cap/owner/canary bindings and writer/auto flags, preserving every
existing guard. It is configuration only: one share, strict KRW 100,000 bound,
at most 30-minute expiry, one working order per intent and one intent per E3 run,
gateway writer and operator-present foreground route owner. No recurrence is
authorized; the design session must store the matching bounded E1 intent. No production provider installation, scheduler or broker call is
part of this amendment. The unscoped, design-session-run KIS mock reconciler now reads
exact attributed ODNOs on the claim's KST dispatch day. A separate per-call
`record_dispatch_evidence=True` opt-in, default false, is required in addition
to confirmed non-dry-run execution to append native evidence; every surviving
claim blocks the account. No current source proves `account_position_reconciled`, so even a
terminal full fill is reported as `retained: position proof unavailable` with
its claim ID unless a position proof exists. hk 2690 (`position_proof.py`,
append-only `review.kis_mock_position_baseline`, design-session-applied migration
`20261109_hk2690_kis_pos_base`) releases a claim only on terminal order
evidence for the exact ODNO and KST day (full fill, confirmed cancel, DAY expiry
past the accept-session deadline with a positive reject read, zero-fill reject)
AND baseline ± attributed fills equal to a complete exact-account balance read
AND the common gate and claim owner. A truncated, missing, malformed, stale or
ambiguous read is unproven, never zero. The route must commit the baseline before
reserving; until a route does, every claim stays retained. Contract:
`docs/contracts/rob-1263-kis-coordination-adapter.md` §6.
Recovery holds the physical and legacy writer keys and treats any unresolved
`kis_mock_scalping` reservation as blocking because it lacks an account fingerprint.
Balance freshness starts before the first page and is checked by the database
after the exact claim row lock; malformed holding identities or quantities never
prove an omitted symbol is zero. Terminal cumulative fills cannot be below an
earlier partial fill; an older partial event whose quantity is missing also blocks.
After release, the attempt-bound gate still rejects the already dispatched key.

### kis_mock 귀속 사슬 — pre-submit 강제

`kis_mock` 주문은 **브로커 전송 전에** 귀속이 확정돼야 한다. 확정 못 하면 주문이 나가지 않는다(fail-closed).

- **모델**: `app/models/review.KISMockSignalLedger` (`review.kis_mock_signal_ledger`) — `correlation_id`/`strategy`/`signal_source` **NOT NULL + 공백거부 CHECK**
- **서비스**: `app/services/kis_mock_attribution.py` — `resolve_attribution`(순수, 실패 시 `MissingAttribution`) / `record_signal` / `mark_signal_outcome`
- **조회**: `app/services/kis_mock_attribution_chain.py::load_attribution_chain` — gap 코드 `signal_missing`/`order_missing`/`order_unattributed`/`reconcile_missing`
- **게이트 위치**: `order_execution._execute_and_record` 최상단 (브로커 read 보다도 앞)
- **런북**: `docs/runbooks/kis-mock-attribution-chain.md`

**호출자 계약(파괴적)**: `place_order(is_mock=True)` 는 이제 `strategy` 필수 — 없으면 `error_code="attribution_required"`. `mirror_cohort="mock_counterfactual"` 은 레인 라벨 자동 판정. `thesis` 는 여전히 불필요.

**주의**: `kis_mock_order_ledger.correlation_id`/`strategy` 는 과거 NULL 행 때문에 nullable 유지 — DB 제약은 pre-submit 신호 테이블에 걸려 있다. 원장 백필은 별건.

### Kiwoom mock 귀속 사슬 — pre-submit 강제 (hk 4723)

`kiwoom_mock`/`kiwoom_mock_us` 주문도 kis_mock 과 동일하게 **브로커 전송 전에** 귀속이 확정돼야 한다. 확정 못 하면 주문이 나가지 않는다(fail-closed).

- **모델**: `app/models/review.KiwoomMockSignalLedger` (`review.kiwoom_mock_signal_ledger`) — `correlation_id`/`strategy`/`signal_source` **NOT NULL + 공백거부 CHECK**, `account_mode IN ('kiwoom_mock','kiwoom_mock_us')`
- **서비스**: `app/services/kiwoom_mock_attribution.py` — `resolve_attribution`(순수) / `record_signal` / `mark_signal_outcome` / `KiwoomMockSignalRecorder`. 실패 계약(`MissingAttribution`/`InvalidStrategy`, `error_code` `attribution_required`/`placeholder_strategy`)과 placeholder denylist 는 kis_mock 모듈의 정의 하나를 그대로 쓴다.
- **게이트 위치**: KR `place_kiwoom_mock_order` 와 US `place_kiwoom_mock_us_order` 의 confirmed 경로 **최상단** — preflight(브로커 read)보다도 앞이며, `order_send_intents` 예약과 POST보다 앞이다. MCP 도구와 제안 어댑터는 각각 이 서비스를 호출한다.
- **순서**: 신호 행 커밋 → `order_send_intents` 예약(`account_scope='kiwoom_mock'`/`'kiwoom_mock_us'`) → 브로커 POST → 원장 행 → 신호 `outcome_state` 표시(`accepted`→`submitted`, 그 밖→`failed`). 표시 실패는 best-effort 이며 귀속 자체는 이미 durable 하다.
- **호출자 계약(파괴적)**: `place_kiwoom_mock_order(dry_run=False)` 와 `place_kiwoom_mock_us_order(dry_run=False)` 는 이제 `strategy` 필수 — 없거나 공백·placeholder 면 `error_code="attribution_required"`/`"placeholder_strategy"`, 신호 커밋 실패면 `signal_record_unavailable` 이며 셋 다 예약 0·송신 0. `dry_run=True` 미리보기는 strategy 없이 동작하고 아무것도 쓰지 않는다. 응답은 `client_order_id`·`correlation_id` 를 돌려줘 신호 행(`correlation_id`)과 원장 행(`client_order_id`)을 잇는다. correlation id 는 송신 키와 같은 `rung` 표기를 포함한다(`None` 은 빈 discriminator, `0` 은 `"0"`) — 같은 날 의도적 동일 주문(다른 `rung`)은 별도 신호 행을 얻는다.
- **귀속 충돌**: 신호 행의 `correlation_id` 는 주문을 가리키고 strategy 를 포함하지 않는다. 그래서 이미 다른 strategy 로 기록된 correlation id 를 재사용하려 하면 `record_signal` 이 `SignalStrategyConflict` 로 거부하고, 호출자는 `signal_record_unavailable` 로 전송하지 않는다(전송하면 주문이 다른 전략에 귀속된다). 같은 strategy 재생은 기존 행 id 를 돌려준다.
- **범위**: KR·US `place` 만. modify/cancel·대사는 이 귀속 사슬 밖이다. `scripts/kiwoom_mock_smoke.py` 는 `strategy="kiwoom_mock_smoke"` 로 귀속한다.

### KIS mock legacy DAY 만료 분류 (Task 881, Q-46)

`kis_mock_ledger_expire_day_orders`는 hermes-paper-kis 전용 수동 도구다.
브로커 조회·변경 없이 로컬 주문 행, 체결 행, XKRX 달력만 읽는다. 전략·귀속 ID,
국내 현금주식 주문 경로의 양성 응답과 정확한 주문번호·시각, 일반 ORD_DVSN
00/01에 맞는 가격·주문형태, 0 체결 기록, N거래일 경과를 모두 증명해야 한다.
N의 기본값은 2다. 불명확하거나 이미 종료된 행은 쓰지 않는다. 확정 쓰기는
KISMockLifecycleService만 수행하며 별도 expired 상태와 제한된 감사 사유에
운영자 결정 참조와 규칙 버전을 보존한다. 두 번째 호출은 감사 횟수까지 순수
무변경이다. 브로커 미체결 증거로 해석하지 않는다. 실행 절차와 잔여 위험은
`docs/runbooks/kis-mock-reconciliation.md`의 #706 항목을 따른다.
일반 lifecycle 쓰기는 행 잠금과 fresh 재조회로 동시 만료를 확인하며, 만료된
행에서는 전이를 거부한다. 조정 작업은 해당 충돌을 이벤트 없는 행별 skip으로
기록한다.

### kis_mock 4행 Q-46 expired[inference] (#1250)

운영자 결정(hk #706 comment 1092, 10-05)으로 kis_mock 원장 80·66·64·63 **정확히
4행**에만 #1112 `expired[inference]` 규칙을 적용하는 일회성 레버다.

- **CLI**: `scripts/expire_kis_mock_rows_by_inference.py` — preview 기본, `--commit`,
  `--ids` 는 정확히 그 4개(부분집합·그 밖 id·중복·범위 거부, DB 연결 전), `--decision-ref`
  는 정확히 `Q-46`, `--reason`/`--actor` 필수, DB 는 `--database-url-env`(값 출력 금지)
- **규칙/쓰기**: `app/services/kis_mock_inference_expiry.py`(순수, 조건별 `_check_*`) →
  `kis_mock_inference_expiry_service.py`(사실 수집·FOR UPDATE 재판정) →
  `KISMockLifecycleService.close_rows_by_q46_inference`(허용 id·open 상태로 가드된
  UPDATE, 4행 아니면 전부 롤백). 브로커 호출·live 원장 읽기 0
- 🔴 **생략은 정확히 2개**: strategy 대조와 reconcile coverage(#1112
  `execution_ledger_covers_order_day` — kis_mock 에는 그 run 이 존재할 수 없음, director-1
  option A). preview 가 행마다 `waived_conditions` 를 출력하고 닫힌 행·감사 행에 caveat 와 함께
  기록한다. 생략은 4-id allowlist 안에서만 존재한다. 나머지 #1112 조건은
  kis_mock 증거로 번역해 전부 판정하고, 한 행이라도 실패하면 배치 전체 무변경:
  수락된 kis_mock KR 현금 BUY(native 응답 rt_cd 0·odno·ord_tmd 일치) · lifecycle
  accepted/pending · DAY(00/01) · 정규장 접수 · #1112 deadline 경과 · 그 주문의 체결 증거
  0(execution_ledger kis/mock 전 source·격리행 포함, 행 자체 체결 reason/수량, 같은
  correlation 행) · 보유 불변(`holdings_baseline_qty` 기록 + 접수 이후일 수 있는 종목 체결 0)
- **닫힌 행**: `expired` + `last_reconcile_detail.reason_code` = #1112 마커
  `expired_inference:kis_regular_day_order_no_broker_original`, `expiry_caveat=no_broker_original`,
  `operator_decision_ref=Q-46`. terminal 이라 open-order·예약·reconcile 리더에서 빠지고
  일반 전이 API 는 거부, #881 도구는 `already_terminal`
- **감사**: append-only `review.kis_mock_inference_expiry_events`(ledger_id UNIQUE, CHECK
  ledger_id ∈ {63,64,66,80}·decision ref Q-46, UPDATE/DELETE/TRUNCATE 트리거 거부).
  🔴 close↔audit 는 DB 가 결속: 같은 batch 로 닫힌 행이 아니면 감사 INSERT 거부, 마커가
  붙은 행은 COMMIT 시 같은 batch 감사 행 필수(deferred constraint trigger — 4 id 밖·
  accepted/pending→expired 외 전이·닫힌 행 재기록도 거부). id 는 정확히 built-in int 4개만
  (float/numpy/bool/str 거부). 쓰기 초크포인트가 배치를 스스로 재잠금·재판정하고, UPDATE 뒤
  모든 체결 소스를 다시 읽어 그 사이 커밋된 체결이면 전체 롤백. COMMIT 시점 deferred 트리거가 주문·종목·형제
  행 체결과 4행 배치를 SQL 로 재확인(재확인 이후 커밋된 체결도 전체 거부). 마커가 붙은 닫힌 행은
  UPDATE·DELETE 전부 거부(terminal — 마커를 지워 재오픈 불가)
  마이그레이션 `20261005_t1250_kismock_inf`(CREATE TABLE 만). 두 번째 commit 은 무변경 no-op
- 🔴 **체결 writer 직렬화 (ROB-1378)**: COMMIT 시점 체결 게이트는 advisory 키
  `hashtextextended('auto_trader:kis_mock_q46_fill_gate', 0)` 를 **배타**로 잡은 뒤 재확인하고,
  kis/mock 체결 writer(`execution_ledger` broker=kis·account_mode=mock 행, `kis_mock_order_ledger`
  의 모든 행 쓰기)는 BEFORE 트리거 `review.kis_mock_q46_fill_writer_lock()` 로 같은 키를
  **공유**로 트랜잭션 끝까지 잡는다 — 진행 중 체결은 close 가 기다렸다 보고 거부, 늦게 온 체결은 close
  뒤에 기록된다. READ COMMITTED 가 아닌 close 는 거부. writer 트리거는 거부·변경 0이며 WHEN 에서 `review.*` 함수를
  호출하지 않는다(#789 Stage 4 함수 ACL — 호출하면 at_app 의 일반 kis_mock 쓰기가 전부 실패). 게이트가 쓰는
  `review.kis_mock_q46_detail_has_fill` 은 at_app 에 EXECUTE 조건부 GRANT. 이 잠금·트리거를
  제거·약화하지 마라. 마이그레이션 `20261016_rob1378_q46_lock`
- **런북**: `docs/runbooks/kis-mock-expired-inference-q46.md`. 실DB 실행은 설계 세션이 맡는다

### KIS Live Order Fill-Evidence Gate (ROB-395)

`kis_live_place_order(dry_run=False)` (KR domestic) records **accepted-only** to
`review.kis_live_order_ledger` — no fill/journal/realized_pnl at send. Fills are
booked only by `kis_live_reconcile_orders` from order-id-keyed
`inquire_daily_order_domestic` evidence (reuses `classify_fill_evidence`).

- **모델**: `app/models/review.KISLiveOrderLedger`
- **서비스**: `app/mcp_server/tooling/kis_live_ledger.py`
- **MCP 도구**: `kis_live_reconcile_orders` (dry_run-default)
- **런북**: `docs/runbooks/kis-live-order-reconcile.md`
- **스코프**: KR live only; US/crypto live unchanged (follow-up)
- **수동 취소 ACK**: 국내 주문 원장의 `raw_response.last_reconcile_detail.cancel_requested_at`를 기록하고 원장을 열어 둔다. 대사는 확인된 누적 체결을 부기한 후 종결한다. 연결 취소 행은 확인 취소 수량과 누적 체결 수량의 합이 원주문 수량과 같고 취소 행의 잔량이 0일 때만 취소 증거다.
- **종료 상태 전용**: `--apply-terminal-only`는 `KIS_LIVE_AUTO_RECONCILE_ENABLED` 하나로 KR `kis_live` 원장의 만료·취소만 반영하고 체결 부기는 보류한다. 자동 체결·저널·실현손익 기록은 기존 두 플래그와 `KIS_LIVE_AUTO_RECONCILE_SAFETY_REVIEW_PASSED` 게이트 뒤에 남으며, 브로커 주문·정정·취소 경로는 바뀌지 않는다 (운영자 결정 `hk:doc decision/2026-11-12/at-rule4-exception-and-design-docs` 항목 1).

### KIS live 일별 주문 조회 — `kis_live_get_daily_orders` (hk 3717)

외부 리서치 세션(dots)용 읽기 전용 MCP 도구. **DEFAULT 프로필에만** 등록된다
(`register_kis_live_order_tools`). 쓰기·reconcile·원장/제안 갱신 없음.

- **구현**: `app/mcp_server/tooling/kis_live_daily_orders.py` — 주문·정정·취소·원장 writer import 없음
  (`tests/mcp_server/test_kis_live_daily_orders.py` 가 AST 로 고정)
- **입력**: `trade_date`(KST 하루 `YYYY-MM-DD`, 미래·범위·malformed 는 브로커 호출 전 거부), 선택 `side`(`buy`/`sell`/`all`)
- **조회**: `inquire_daily_order_domestic(start=end=그날, stock_code="", max_pages=100)` — reconcile 과 같은
  exhaustive 기본값(ROB-903 display fast-path 아님). 페이지 중복 행은 `odno` 로 dedupe.
  취소확인 행(`orgn_odno` 설정, `original_order_id` 로 원주문 링크)과 `rjct_qty > 0` 행도 전부 반환한다.
- **`broker_status`**(`broker_status_basis="broker_fields"`): 브로커 필드만으로 `filled`(`tot_ccld_qty == ord_qty > 0` 일 때만) /
  `partially_filled` / `working` / `cancelled`(실제 취소 증거 — `cncl_yn=Y` 또는 측면명의 '취소' 토큰, `live_order_expiry.row_has_cancel_evidence`; `orgn_odno` 는 정정확인 행도 가리키므로 링크일 뿐 취소 증거가 아니다) / `rejected_or_expired_eod` / `unknown`.
- **`system_status`**: `review.kis_live_order_ledger` 의 같은 주문번호 **AND 그 행 `trade_date` 의 KST 날짜가 요청일**일 때만
  `{status, lifecycle_state}` 를 붙인다(주문번호는 날짜를 넘어 재사용되며 원장 `order_no` 는 UNIQUE). 행이 없으면 null.
  `system_status_basis="inference"` 는 같은 주문번호이고 같은 주문 인스턴스(idempotency key 또는 correlation id 일치)인
  `order_proposal_rungs` 행이 #1112 마커(`expired_inference:kis_regular_day_order_no_broker_original`)를 가질 때만이고,
  그 외 원장 행은 `"ledger"`. 🔴 이 마커는 원장 행이 아니라 rung 의 `void_reason` 에만 있다(운영자 답, hk 3717).
  DB 읽기 실패는 도구를 실패시키지 않고 `system_status=null` + `system_status_error`(클래스명).
- **`complete`**: 브로커 페이징이 정상 종료됐을 때만 `true`. `max_pages` 에 닿으면 클라이언트가 부분 행을 버리고 예외를 던지므로
  도구는 `complete=false, orders=[], pages=max_pages, error_class` 를 반환한다 — **잘린 날은 행을 돌려주지 않는다.**
  그 밖의 오류는 닫힌 모양 `{error_code, error_class}`(브로커 원문 메시지 없음).
- 🔴 REST 에는 체결 시각이 없다 — 반환하지 않는다(`fill_time_available=false`).
- 🔴 **#678 불변**: 이 도구는 `HARNESS_DENIED_TOOLS`(basis `live_session_harness_denied_678`)에 들어 있어 어떤 live 레인
  route 계약에도 광고되지 않고, 레인 allowlist·robin-prefect `LIVE_ALLOWED_TOOLS` 에 추가하지 않는다.
  `kis_live_get_order_history` 와 `inquire_daily_order_domestic` 은 변경 없음.
- **테스트**: `test_kis_live_daily_orders.py`(순수·fake client), `test_kis_live_daily_orders_db.py`(테스트 DB 로더)

### KIS 체결별 실현 수수료·세금 출처 (L11, hk 4192)

저장소에서 확인되는 국내 `TTTC8001R`(`app/services/brokers/kis/constants.py:85-88`) 및 해외 `TTTS3035R`(`app/services/brokers/kis/constants.py:138-141`) 조회는 GET 체결/주문 히스토리다(`app/services/brokers/kis/domestic_orders.py:850-857`, `app/services/brokers/kis/overseas_orders.py:762-770`). 현행 저장소 코드와 포함 문서는 이들이 체결별 실현 수수료와 세금을 제공한다고 입증하지 않는다. 외부 KIS API에 해당 endpoint가 없다는 뜻은 아니다(`[INFERENCE]`). 확인 근거와 제한은 `docs/research/4192-kis-realized-cost-source.md`에 둔다.

출처가 확인될 때까지 KIS 실현 비용은 `not_provided`로 취급하고 연구 reader는 이를 추정치(`estimated`)와 분리한다. REST normalizer의 fee 필드 누락 시 0 대체(`app/services/execution_ledger/normalizers.py:309-310`, `339-340`)는 관측된 수수료 0의 증거가 아니다. L11은 조사 문서 변경만이며 client, writer, 과거 행, 게이트, scheduler를 바꾸지 않는다.

### KIS Day-Order Expiry by Accept-Session × Side (ROB-671)

`kis_live_place_order` 응답의 `expected_expiry`/`expiry_reason` 및
`kis_live_get_order_history` 행의 `expiry_reason` 은 **접수 세션 × 매매구분**으로
결정된다. 순수 offline 분류기(`app/services/brokers/kis/live_order_expiry.py` —
stdlib only, 브로커/DB/네트워크/캘린더 import 없음, 주문 hot path 무네트워크 보장):

- 세션 창(KST, 마감 배타): premarket 08:00–08:50 / regular 09:00–15:30 /
  nxt_after 16:00–20:00 / 그 외 off.
- **정규장 SELL 은 NXT 로 연장**되어 20:00 KST 까지 유효(SOR 현금매도 NXT carry).
  → "내 매도주문이 죽었나?" 오판 금지. reason=`nxt_carry`.
- 정규장 BUY 는 **보수적 기본값 20:00 KST** (오늘 동작 유지), reason=
  `regular_buy_conservative_20_00`. ROB-657 이 관측한 정규장 매수 15:30 사멸은
  세션 만료가 아니라 **D+2 미결제(현금) 취소**(ROB-625 KRW variant)일 수 있어
  **원인 미확정**. 공격적 `15:30` 다운그레이드(reason=`regular_buy_unsettled_15_30`)
  는 구현되어 있으나 `KIS_REGULAR_BUY_UNSETTLED_EXPIRY_1530=true` (기본 off)
  게이트 뒤에 있으며, **라이브 측정으로 원인 확정 후에만** 활성화한다.
- premarket/nxt_after → 20:00(`nxt_carry`). off 창 접수 → 20:00(`unknown_session`).
- US(해외) 주문 history 행의 `expiry_reason` 은 `us_day_order` placeholder(NXT 없음).

reconcile 종료 분류(`classify_day_order_expiry`)는 변경 없음 — 여전히
evidence-first / fail-closed.


### 7-D stale blocker night sweep + KIS expired[inference] (#1112)

7-D(종목당 활성 매수 1건)를 영구 차단하던 stale 행을 **기록만으로** 닫는다. 주문 생성·정정·취소·브로커 호출 0.

- **야간 스윕**: `order_proposal.night_sweep` (`app/tasks/order_proposal_expiry_tasks.py`) → `order_proposal_tools.run_order_proposal_night_sweep`.
  ① ROB-897 `sweep_expired` 를 **좁힌 범위**로 재사용 — group `proposed` 이고 모든 rung 이 `draft`/`pending_approval`/`needs_reconfirm` 인 `valid_until` 경과 제안만 `expired`, rung `void_reason=expired_valid_until_night_sweep`. `revalidating`/`approved`/제출 이후 rung 이 하나라도 있으면 skip. 범위 인자는 좁히기만 한다(voidable 집합과 교집합).
  ② KIS 잔존 rung 추론 종결(아래).
- 🔴 **스케줄 선언만, 등록 0**: cron `30 16 * * 1-5`·`0 7 * * 1-5`(Asia/Seoul)는 `ORDER_PROPOSAL_NIGHT_SWEEP_SCHEDULE_ENABLED`(기본 false)일 때만 import 시점에 라벨로 붙고, 본문은 `ORDER_PROPOSAL_NIGHT_SWEEP_ENABLED`(기본 false) 뒤. 활성화(플래그 + 스케줄러 재시작)는 desk 결정.
- **expired[inference]** (`app/services/order_proposals/kis_leftover_inference.py` 순수 규칙 + `kis_leftover_inference_service.py` I/O): `kis_live`/`equity_kr` BUY `resting` rung 을 브로커 원본 없이 `expired` 로 닫는 조건은 **전부**: 소유권 검증된 단일 open(`accepted`/`pending`) KIS 주문원장 행 · proposal·원장 모두 `limit`/`market`(DAY) · 송신·브로커 `ord_tmd` 가 XKRX 달력 정규장 안 + ROB-671 창 `regular` + 보고 venue 가 KRX/SOR(또는 미보고) · `now` 가 **max(접수일 15:30 KST, 달력 마감, ROB-671 기대만료)** 초과(기본 SOR 매수 = 20:00 → 16:30 스윕은 추론 안 함, 07:00 스윕이 닫음) · 성공·커밋된 KIS execution-ledger reconcile run 이 접수~deadline 을 덮고 deadline 이후 종료 · 그 주문의 fill(웹소켓 포함)·부분체결 없음 · 종목 원장 행 존재 + 접수 이후 종목 fill 0(순증감 0 이어도 차단). 하나라도 불만족/판독불가면 **차단 유지**. 적용은 group row lock 후 사실을 재조회·재판정해서만 쓴다.
- 🔴 **마커**: rung `void_reason=expired_inference:kis_regular_day_order_no_broker_original`(group `cancelled_or_expired`). `order_proposal_get/list` rung 투영에 `expiry_basis="inference"`·`expiry_caveat="no_broker_original"` 가 이 마커일 때만 붙는다. `review.kis_live_order_ledger`·`execution_ledger` 는 **쓰지 않는다**(브로커 증거 원장 불변). 추론 후 실체결이 오면 원장은 정상 기록되고 rung 은 terminal 이라 투영되지 않는다 — 마커로 감사.
- **7-D 차단 사유**: `order_proposal_list(include_kr_buy_blocking=true)`(기본 false·기본 출력 불변) → `kr_buy_blocking`: 비터미널 KR buy 제안 rung 마다 `proposal_id`·`rung_id`·`rule`(`nonterminal_buy_proposal`/`stale_proposal_past_valid_until`/`kis_resting_rung_inference_conditions_not_met`/`kis_resting_rung_inference_eligible_pending_sweep`/`broker_live_rung_awaiting_broker_evidence`) + KIS resting 은 조건별 판정, 그리고 최근 7일 스윕/추론으로 닫힌 행(`basis`·`cleared_at`·`caveat`). 읽기 시점 제외 없음 — DB 에 terminal 로 써진 행만 빠진다. 범위는 제안 행뿐(Toss 원본·KIS `open_buy_evidence` 는 별도 입력, 부재 증명 아님). 판독 실패는 `state="unknown"`.
- **알려진 한계**: 라이브러리 XKRX 달력은 수능일 16:30 마감을 모델링하지 않는다 — 기본 SOR 매수는 20:00 deadline 이라 무관. deadline 이 15:30 으로 내려가는 두 경우(브로커 venue 가 `KRX` 로 보고된 주문, 또는 `KIS_REGULAR_BUY_UNSETTLED_EXPIRY_1530` 플래그가 켜진 SOR 매수)에만 수능일 15:30–16:30 잔여가 남는다. 적용은 07:00 스윕이면 무관, 16:30 스윕에서 그 날 마감 직후 한 차례만 해당.
- **7-D 카운트 범위**: lifecycle 비터미널 group **또는** 비터미널 rung 을 하나라도 가진 group(예: `superseded` 뒤에도 남은 `acked`/`resting` 매수)을 센다.
- **테스트**: `tests/services/order_proposals/test_kis_leftover_inference.py`(조건별 단독 실패), `test_kis_leftover_inference_mutants.py`(디스크 카운트 mutant + 주문경로 import 가드), `test_night_sweep_unit.py`, `test_night_sweep_db.py`(A1 브로커 트랩·A5 멱등).

### US & Crypto Live Order Fill-Evidence Gate (ROB-407)

**Upbit·KIS US 체결 부기(hk 11167)**: 브로커·환율 조회 후 원장 행을 `FOR UPDATE SKIP LOCKED`로 다시 읽고 잠긴 행은 `skipped_row_locked`로 건너뛴다. 브로커 누계를 소수 8자리로 반올림(ROUND_HALF_UP)해 잠금 시점 부기량보다 작으면 `noop_stale_evidence`로 두며, 스캔 때와 부기량이 같을 때만 `requires_manual_review`를 표시하고 `last_reconcile_detail`에 `evidence_contradiction`을 남긴다. 증분이 없으면 스캔 뒤 닫힌 행은 `noop_terminal`로 유지하고 그 외에는 `noop_already_booked`로 결과만 갱신한다. 증분이 있으면(`booked`) 잠긴 행의 최초 체결 여부와 저널 ID를 기준으로 체결 근거 확인·거래 저장·매수 저널 생성 및 연결 또는 매도 FIFO 청산·원장 갱신을 한 번에 커밋한다. 오류 시 전체 롤백하며 토스와 같은 일시적 DB 오류는 `deferred_transient_retryable`로 두고 다음 패스에서 재시도한다. 제안 단계 반영은 커밋 뒤에 하며 미리보기는 잠금과 쓰기를 생략한다.

**Upbit 최초 체결 부기(hk 11143)**: 유효한 `execution_ledger`에서 대사·수동 가져오기와 중복된 웹소켓 체결을 제외한 수량이 브로커 누계와 소수 8자리까지 같아야 한다. 주문·관측 시각이나 확정 출처의 주문 합계(`fill_seq=0`)가 있으면 거부하고, 구형 NULL 시각 기준은 허용한다. 마지막 체결 시각을 거래일·매도 청산 시각·매칭할 매수 저널의 생성 상한으로 쓴다. 미입증 시 미리보기와 실제 대사 모두 부기를 보류하고 실제 대사만 사유를 남겨 재시도한다. 송신 직후 인라인 확인만 부기 시각을 대신 쓸 수 있다. 주문 통화의 수수료가 모든 체결에 기록된 경우만 합산하며 구형 NULL 기준은 양수만 인정한다. 수수료 미확인(`fee_not_recorded`)과 매도 미매칭은 상태와 함께 기록한다. 미매칭은 부기를 유지하고 `unmatched_sell_quantity`와 미매칭·매도 수량을 남겨 수동 검토하며, 수수료도 없으면 `fee_reason`을 덧붙인다. 닫힌 로트가 없으면 두 손익률은 NULL이다.

**나눠 체결된 주문의 추가 체결분 부기(hk 11176)**: 잠금 행의 `filled_qty`가 이미 0보다 크고 브로커 누계가 더 크면 추가 체결분이다(Upbit·KIS US·Toss, 최초 부기는 그대로). `review.trades` 행은 `trade_id`를 따라 브로커의 누적 수량·평균가·금액으로 같은 트랜잭션에서 올리고, 새 수량의 단가는 잠금 행으로 `(누적수량×누적평균 − 부기수량×부기평균) / 추가수량`을 Decimal로 계산한다(부기 평균이 없으면 누적 평균). 매수는 추가 수량과 그 단가로 매매일지 로트를 하나 더 만들어 같은 거래에 그 로트의 `journal_id`로 연결하며 원장 `journal_id`는 첫 로트를 유지하고, 매도는 추가 수량만 그 단가로 FIFO 청산한다. 매도 손익 4열(`fx_pnl_krw`·`security_pnl_usd`·`security_pnl_krw`·`total_pnl_krw`)은 열마다 저장값에 이번 값을 더하고, 어느 한쪽이 없으면(FX 없는 로트·미매칭 수량 포함) NULL이며 부분합을 합계로 저장하지 않는다. `trade_id`가 없거나 거래 행이 계좌·종목·방향·수량 확인을 통과하지 못하면 `noop_unverified_trade`·`trade_booking_conflict`, 새 수량의 단가가 0 이하면 `noop_inconsistent_fill_price`·`invalid_incremental_fill_price`로 `requires_manual_review`를 내고 사유만 기록하며 상태·수량·거래·매매일지·체결 원장은 바꾸지 않는다. `trades.fee`는 Toss와 Upbit(`paid_fee`가 있을 때, 아래 hk 11194)만 누적 수수료로 올리고 KIS US는 최초 값을 유지한다. 매수 로트의 FX는 이번 패스의 값이고 KIS KR·Kiwoom 부기는 바뀌지 않는다. 최초 매도 부기에도 같은 완전성 판정을 써서(hk 11180, 「최초 부기는 그대로」의 4열 예외) 소비한 로트 중 매수 FX나 매수 단가가 없는 것이 있거나 미매칭 수량이 있으면 손익 4열을 부분합이 아닌 NULL로 두고 이후 추가 체결분에도 NULL을 유지한다. Upbit·KIS US의 `noop_unverified_trade`·`noop_inconsistent_fill_price`는 dry-run이 아니면 원장 수량·상태·거래·매매일지는 그대로 두고 `noop_already_booked`처럼 브로커 증거로 제안 rung만 반영한다.

**Upbit 일부 체결 후 취소와 수수료(hk 11194)**: 주문 상세가 `state=cancel`이고 체결 수량과 잔량이 모두 0보다 크면 체결을 부기하면서 원장 행을 `cancelled`(부기한 수량·평균 유지)로 닫고(새 체결이 없으면 `marked_cancelled`) rung도 체결 수량을 유지한 채 `cancelled`로 끝내며, 부기가 거부되면 행은 열린 채다. Upbit `trades.fee`는 증명된 체결의 수수료가 우선이고 없으면 주문 상세의 누적 `paid_fee`(유한한 양수)를 쓰며 (추가 체결분은 `paid_fee`로 갱신), 둘 다 없으면 기존 처리 그대로다. 마감 다이제스트는 이렇게 닫힌 Upbit 행의 체결분을 거래일 기준으로 계속 포함한다.

**제안 rung 증거 소유권(hk 11201)**: `record_fill_evidence`에 브로커 주문번호가 있으면 계좌 모드 필터를 유지한 채 그 번호의 소유 rung을 먼저 찾고, 소유 rung이 증거 수용 상태가 아니면 다른 rung을 읽거나 쓰지 않고 종료한다. 소유 rung이 없으면 cancel/replace 대상을 가리키는 수용 가능 rung은 기존처럼 매칭하고, 그마저 없으면 `broker_order_id IS NULL`인 수용 rung 하나만 idempotency key 다음 correlation id로 허용하며 브로커 주문번호가 다른 비-null 일치는 건너뛰고 같은 키의 null 일치가 둘 이상이면 경고 로그를 남기고 거부한다.

**KIS US 종료 상태 전용 (hk 4179)**: `scripts.kis_us_auto_reconcile --apply-terminal-only`는 기본 false인 `KIS_US_TERMINAL_AUTO_RECONCILE_ENABLED` 하나로 KIS US 원장의 증거 기반 만료·취소만 반영하고 체결 부기는 보류한다. 자동 체결·저널·실현손익은 기존 게이트 뒤에 남으며, 브로커 주문·정정·취소 경로는 바뀌지 않는다 (운영자 결정 `decision/2026-11-12/at-b02-reconcile-and-3792` 항목 2). dry-run에서 닫을 행이 있으면 경고와 exit 3이다.
terminal-only는 기존 분류·전처리·scan과 같은 `limit` 상한을 쓰고 체결 부기만 보류한다. 사람이 봐야 할 행(`requires_manual_review`·미확인 행·체결 보류)은 CLI에서 경고와 exit 3이고, 실행 실패나 불완전(커널 `success=false`·행 `error`·잘린 scan·sweep/projection 실패·batch 빌드 오류)은 exit 4이며 DAG에서 단계 실패가 된다. 전체 `--apply`에서 `booked` 행은 정상 부기이므로 clean이다.

**Upbit 일일 실계좌 부기 (hk 11186)**: `scripts.upbit_live_auto_reconcile`는 기본 미리보기이며 `--apply`는 기본 false인 `UPBIT_LIVE_AUTO_RECONCILE_ENABLED`가 true일 때만 full 대사와 체결 부기를 수행한다. pi의 `at-upbit-ws` 컨테이너에는 `swap-singletons.sh`가 이 스위치만 `-e`로 준다(hk 11257, `decision/2026-12-27/at-upbit-fill-booking-on-event`). 공유 env 파일과 다른 컨테이너는 바뀌지 않는다.

**Upbit 주문 종료 즉시 부기 (hk 11171)**: 같은 스위치가 정확히 `True`이면 `websocket_monitor.py`의 Upbit 모드는 `done`·`cancel` 이벤트의 기존 처리가 끝난 뒤 그 주문 하나를 수신 루프 밖에서 `live_reconcile_orders_impl(order_id=uuid, dry_run=False, rung_sweep=False)`로 부기하며, 스위치가 꺼져 있으면 러너를 만들지 않는다(운영자 결정 `decision/2026-12-27/at-upbit-fill-booking-on-event`). 시도는 5·15·60초 간격으로 최대 3회이고, 주문당 작업은 하나이며 커널 호출은 한 번에 하나씩 실행한다. 끝내 부기하지 못한 주문과 종료 시 20초 안에 끝내지 못한 주문은 경고 로그에 남고 하루 점검(hk 11186)이 처리한다.

**공통 증거 경계 (hk 4541/4606)**: `full`·`terminal_only` 모두에서 브로커 증거는 종결 전이·체결 부기 전 한 지점에서 `classify_live_evidence_boundary`(`app/mcp_server/tooling/live_order_evidence.py`, 어휘는 `evidence_boundary.py`)로 `usable`/`contradictory`/`incomplete`로 분류된다. `contradictory` = 기록된 양수 체결(행 `filled_qty` 또는 in-effect `execution_ledger`의 주문-동일성 일치 행, `execution_ledger/recorded_fills.recorded_fill_qty_for_order`) 대 브로커 무체결 종결 증거(`expired`/`cancelled`); `incomplete` = 결측·음수·비유한·정수 필수 브로커(KIS)의 비정수 수량, 비정상 가격, 또는 무체결 종결 판정에 실린 양수 수량. `contradictory`/`incomplete` 증거는 행과 proposal rung을 절대 닫지 않는다 — 행은 열린 채 `reason_code` `evidence_contradiction`/`evidence_incomplete`와 수동 검토 표시로 남고(비-dry-run은 `last_reconcile_detail`에 사유를 기록하되 status/lifecycle은 그대로라 재scan에서 다시 보인다), 부분 체결 행은 `full`의 기존 fill 경로로만 닫힌다(`terminal_only`에서는 deferred 유지). `usable` 증거의 동작은 모드별 기존 그대로다.
...
시장가 crypto 주문의 경우 전송 즉시 inline으로 Reconcile을 자동 수행하여 체결 장부를 확정합니다.

- **모델**: `app/models/review.LiveOrderLedger`
- **서비스**: `app/mcp_server/tooling/live_order_ledger.py`, `app/mcp_server/tooling/live_order_evidence.py`
- **MCP 도구**: `live_reconcile_orders` (dry_run-default)
- **런북**: `docs/runbooks/live-order-reconcile.md`
- **스코프**: US/해외 및 crypto live 주문 전체.

### Kiwoom Mock Account Lifecycle (ROB-97 / ROB-319)

> 하드룰에서 은퇴 (retired from hard rules 2026-12-14). 기존 계약을 아래에 보존한다.

15. **Kiwoom ACCEPTANCE authority cessation (ROB-1340)**: confirmed BUY·cancel·reconcile은
    하나의 PostgreSQL coordination scope에서만 수행한다. cancel 직전 ownership 상실 시
    취소를 보내지 말고 cycle JSON live-order-risk를 먼저 append한 뒤 기존 Telegram
    notifier로 알린다. authority attempt/terminal DB 행은 append-only이며 current-cycle
    완전 열거 + exact committed receipt coverage + active-hold 0일 때만
    `RELEASE_VERIFIED`다. 빈 lock, pool close, PID 부재만으로 승격 금지.

Kiwoom **모의투자** 전용 MCP order/account lifecycle. KR 8개 도구는 `account_mode="kiwoom_mock"`(KRX). US는 `kiwoom_mock_us_*` 변형(account_mode="kiwoom_mock_us", US 전용 앱키 4종 env, order-id 9자리 — 07-20 full 스모크 실측 확정; hk 4754에서 원장·제안·대사까지 연결).

- **ROB-1340 ACCEPTANCE authority cessation**: confirmed ACCEPTANCE의 BUY→즉시
  journal→resting read→CANCEL→즉시 journal→reconcile은 하나의 PostgreSQL
  `CoordinationScope` 안에서만 실행한다. cancel 직전 ownership 상실 시 cancel을 보내지
  않고 `MANDATORY_CANCEL_BLOCKED_BY_AUTHORITY` live-order-risk를 cycle JSON에 먼저
  append한 뒤 기존 Telegram notifier로 알린다. exact BUY ACK부터 cancel 종료 사이의
  다른 예외도 `POST_ACK_CANCEL_WINDOW_EXCEPTION`으로 같은 write-before-notify 계약을
  따른다. `return_code=0`인데 `ord_no`가 빈 값/비숫자인 접수 응답은 그보다 앞선 전용
  `POST_ACK_ORDER_ID_UNREADABLE` risk로 기록하며 `order_id=None`, local correlation과
  bounded raw-response summary만 남긴 뒤 알린다. 프로세스 제어 `BaseException`은 관측 뒤
  그대로 다시 올린다. authority start/terminal은 전용
  append-only DB table의 current-cycle 완전 열거와 exact receipt coverage가 있어야만
  `RELEASE_VERIFIED`다. 빈 lock/close/PID 부재만으로 승격하거나 receipt를 reporter가
  만들지 않는다. 상세 복구·신뢰 한계는
  `docs/runbooks/kiwoom-b0x-bounded-send.md`를 따른다.

- **MCP 도구**: `app/mcp_server/tooling/orders_kiwoom_variants.py` — `kiwoom_mock_preview_order`, `kiwoom_mock_place_order`, `kiwoom_mock_modify_order`, `kiwoom_mock_cancel_order`, `kiwoom_mock_get_order_history`, `kiwoom_mock_get_order_detail`, `kiwoom_mock_get_positions`, `kiwoom_mock_get_orderable_cash`
- **주문 원장·송신 예약 (hk 4712/4722/4734)**: confirmed place 는 귀속 신호 → preflight → `order_send_intents` 예약(KR `account_scope='kiwoom_mock'`·US `'kiwoom_mock_us'`) → POST → `review.kiwoom_mock_order_ledger` 행 → 신호 결과 순서다. 원장 단일 writer는 `app/services/kiwoom_mock_order_ledger_service.py`의 `KiwoomMockOrderLedgerService`이고 `accepted`는 broker order id가 있어야 하며, 송신 후 불명은 `uncertain`으로 남기고 재송신하지 않는다. modify/cancel은 이 원장·제안 place 경로 밖이다.
- **여러 전략이 한 계좌 (hk 5421)**: 확정 place 는 preflight 부터 원장 행까지 계좌별 advisory lock 아래에서 돌고, 예약 직전에 sleeve 매도 수량(자기 귀속 보유 − 자기 미체결 매도)과 sleeve 예산을 검사한다. sleeve 없는 매도는 sleeve 지분이 있는 종목에서 거부되고, 종목의 귀속을 증명할 수 없으면 모든 sleeve 매도를 거부한다. 정본은 승인·shadow 계약의 「Kiwoom 모의 한 계좌를 여러 전략이 나눠 쓰기」.
- **대사 CLI**: `scripts/kiwoom_mock_auto_reconcile.py` — 기본 dry-run, `--apply-terminal-only`는 시장별 terminal 게이트, `--apply`(KR full)는 두 full 게이트 뒤에서만 `execution_ledger` 델타와 reconcile-run 행을 쓰고, 부킹한 델타마다 `review.trades`·`TradeJournal`·FIFO 청산·실현손익을 같은 트랜잭션에 투영한다 (hk 4802 — 위 Execution Ledger HTTP Ingest의 Kiwoom 모의 행 참조).
- **클라이언트**: `app/services/brokers/kiwoom/` — `client.KiwoomMockClient` (transport, host allowlist), `domestic_orders.KiwoomDomesticOrderClient` (buy/sell/modify/cancel), `domestic_account.KiwoomDomesticAccountClient` (orderable-amount/balance/order-status/order-detail)
- **스모크 CLI**: `scripts/kiwoom_mock_smoke.py` (default-disabled, 3 modes: preflight/preview/full)
- **런북**: `docs/runbooks/kiwoom-mock-smoke.md`

**ROB-319에서 완성된 것**:
- account-read 도구(`get_orderable_cash`/`get_positions`/`get_order_history`)는 stub-success가 아니라 `KiwoomDomesticAccountClient` 실 호출 결과를 반환. `success`는 broker `return_code`에서 파생(`_derive_broker_success`), raw `broker_response` 첨부.
- `get_orderable_cash`: symbol 있으면 `get_orderable_amount`, 없으면 `get_balance`. cash를 확정 파싱 못하면 `cash: null` + `cash_source: "*_unparsed"` (fake 금지).
- confirmed `modify_order`/`cancel_order`는 `KiwoomDomesticOrderClient`로 연결. modify는 `new_price`+`new_quantity` 둘 다, cancel은 `symbol`+`cancel_quantity` 필수. 비-zero `return_code`는 fake success 아닌 broker-evidence 실패로 표면화. 이 modify/cancel 경로는 `kiwoom_mock_order_ledger`·귀속 신호·`order_send_intents` 예약·`order_proposals` 제출을 타지 않는다(place 전용 경계).

**공식 스펙·모의 실측 정합 (hk 5419)**: 근거는 키움 REST 스펙(374 TR)과 2026-11-19 pi 모의 실측이며 스펙 자체는 레포에 두지 않는다.
- **TR 페이싱**: 모의는 api-id별 초당 1회다. `KiwoomMockClient`(KR)와 `KiwoomMockUsClient`가 같은 프로세스 로컬 리미터(`constants.TR_MIN_INTERVAL_SECONDS`=1.2초)를 `_before_api_dispatch`에서 쓴다 — 같은 api-id 연속 호출만 대기하고 다른 api-id는 기다리지 않는다. 핸들러가 호출마다 새 클라이언트를 만들므로 리미터 상태는 인스턴스가 아니라 앱 키(해시)별 프로세스 전역 레지스트리(`_SHARED_TR_LIMITERS`)에 둔다 — KR·US는 앱 키가 달라 서로 독립이다. 시계·sleep을 주입한 클라이언트(테스트)만 전용 리미터를 쓴다. 대사 기본 간격(`DEFAULT_MIN_REQUEST_INTERVAL_SECONDS`)과 `kiwoom_mock_smoke` 페이싱도 1.2초다.
- **원주문 귀속**: 취소·정정은 새 주문번호의 확인 행으로 오고 원주문은 `ori_ord`(kt00007)·`orig_ord_no`(kt00009·ust21050·ust21510)로만 가리킨다. 빈 값·전부 0(`0000000`/`000000000`)은 원주문 없음이고 숫자가 아니면 증거 불가(`broker_rows_unparseable`)다. 분류기는 그 필드가 원장 주문번호와 같은 행(심볼 불일치는 `attribute_mismatch`)이 깨끗한 **취소 확인**일 때만 원주문의 취소 marker로 합산한다(완료 증거: kt00007 `취소확인`, kt00009 취소 행의 양수 `cnfm_qty`, US `취소완료` — `취소주문`/`접수`만 있는 요청 행은 확인이 아니며, 자식 주문은 원주문을 가리키는 행으로 식별하되 그 자식 번호의 **모든 뷰**(원주문 필드가 없거나 0이거나 다른 주문을 가리키는 행 포함)가 같은 원주문을 가리키며 완료를 입증해야 하고, 한 뷰라도 요청만이거나 거부·무효·만료·모호·정정 혼합이면 같은 자식의 다른 뷰나 깨끗한 형제 자식이 있어도 `child_operation_unresolved`다. 원주문 자신의 행이 따로 종결을 증명하면 그 증거가 우선한다. 자식 행으로만 종결을 보일 때는 모든 종결 경로(status-only·무체결·부분 체결)에서 원주문 행 중 잔량을 *보고하는* 뷰(kt00007 `ord_remnq`, US 두 목록)가 전부 0이어야 하고 하나라도 양수·결측·판독불가면 `original_remainder_unproven`이다 — kt00009의 잔량은 파생값이라 증명도 반증도 못 한다) — 거부·무효·만료·모호한 자식 행은 자식 작업의 실패일 뿐 원주문의 종결 증거가 아니므로 원주문 자신의 행이 따로 종결을 증명하지 않으면 `child_operation_unresolved`(수동 검토)다 — 확인 행 자신은 원장 주문이 아니므로 별도 `unknown`으로 나오지 않는다. 🔴 `취소`의 두 절반(자기 acknowledged 취소 요청 + 브로커 확인)은 그대로이고, 확인 행의 수량은 원주문 수량 검사에 쓰지 않는다. 정정 확인 행은 `replaced_by_modification`(수동 검토, `unknown`)이다 — 원장에 정정 terminal이 없으므로 취소·만료로 추측하지 않는다. `취소`와 `정정` 텍스트가 같이 있는 자식 행은 `child_operation_unresolved`다.
- **US 체결가·무효주문**: ust21510·ust21050의 `cntr_uv`를 `Decimal`로 읽어 판정 결과 가격(`average_price`, 보고 출력은 정확한 문자열)에 싣는다. 체결 수량이 있는데 `cntr_uv`가 결측·0 이하·비정상이면 목록 증거를 불완전(`us_fill_price_incomplete`)으로 취급해 어떤 terminal 판정도 하지 않는다. 🔴 US 체결 부킹은 여전히 `deferred_fill_booking`이다. `ord_stat` `무효주문`은 무체결 reject terminal이며 체결 수량이 있으면 `invalid_order_reports_fill`(수동 검토)이다 — 원장에 기록된 체결과의 충돌은 기존 `recorded_fill_contradicts_broker`다.
- **ust21510 목록 키**: 스펙 응답 예시의 오타 `result_lsit`를 ust21510에 한해 받는다. `result_list`와 `result_lsit` 중 정확히 하나만 있을 때 그 목록을 쓰고, 둘 다 있거나 둘 다 없으면 완전 목록이 아니므로 부재 판정을 하지 않는다(`us_today_orders_unparseable`/`broker_rows_unparseable`). ust21050은 오타 키를 받지 않는다.
- **OAuth `expires_dt`**: 스펙에 시간대가 없다. KST(Asia/Seoul)로 해석한다 — UTC 해석보다 9시간 이른 만료라 죽은 토큰을 오래 쓰지 않는 보수적 선택이다(mock `auth.py`·live read-only `live_market_data.py` 둘 다).
- **b0x KR 평가금액**: kt00018 행의 평가금액 필드는 스펙의 `evlt_amt` 하나뿐이다.

**안전 경계**:
- **Mock 호스트 only**: `mockapi.kiwoom.com`만 허용 (`KiwoomMockClient` base-URL 거부 + build 후 host 재검증); live `api.kiwoom.com`은 선택 불가 방어 상수
- **Default-disabled**: `KIWOOM_MOCK_ENABLED=true` + `KIWOOM_MOCK_APP_KEY/APP_SECRET/ACCOUNT_NO` 미설정 시 fail-closed
- **`dry_run=False` requires `confirm=True`**: 모든 주문 mutation 도구
- **KR 도구는 KRX only**: `NXT`/`SOR`/비-KRX 거부 (네트워크 호출 전). US 도구는 별도 `kiwoom_mock_us_*` 경로만 사용
- **No secrets printed**: CLI는 missing env key **이름만** 보고, 값 출력 없음
- **Cancel-before-submit**: `full` 모드는 cancel이 wired이기에만 실주문 제출; finally-block에서 항상 cancel 시도 후 reconcile

**US 모의 계좌 확장 (hk 4754, 3797 T-P8)**:
- **하나의 송신 경계**: `kiwoom_mock_us_place_order` MCP 도구와 `order_proposals` 제출 어댑터는
  `app/services/kiwoom_mock_place.py`의 `place_kiwoom_mock_us_order` 하나를 호출한다. 순서는 KR과
  같다 — 귀속 신호(`account_mode='kiwoom_mock_us'`) → 사전 점검(`stex_tp` 해석 + `trde_tp`/가격 형식)
  → 송신 전 예약(`order_send_intents.account_scope='kiwoom_mock_us'`) → 주문 정확히 1회 → 원장 행
  → 신호 결과. 예약에서 끝까지 가는 공통 꼬리는 `_execute_reserved_send` 하나이므로 이중 송신
  방어·미확정 처리·원장 쓰기 규율은 두 시장에서 같은 코드다.
- **원장 정체성**: `review.kiwoom_mock_order_ledger` 한 테이블에 `account_mode='kiwoom_mock_us'` +
  `market='us'` + `instrument_type='equity_us'` + `currency='USD'` 로 쓴다(테이블 CHECK가 네 값을
  결속). `trading_day`는 ET 거래일이며 20:00 ET(서머타임 반영)에 넘어간다(ROB-1379
  `us_trading_day_window`를 재사용한다). 송신 키는 `kwoomus-<sha16>`이고 `100`과 `100.00`은 같은
  주문이다. 브로커 주문번호는 문서상 9자리 숫자이며 `validate_us_order_id`를 통과하지 못하는 값은
  `accepted`가 아니라 `uncertain` 원장 행이 된다.
- **대사**: `scripts/kiwoom_mock_auto_reconcile.py --market us`가 `ust21510`(당일 주문·체결, detail
  역할)과 `ust21050`(미체결, status 역할)을 `cont_yn`/`next_key`로 끝까지 읽어 KR과 같은 순수 분류기
  (`app/services/brokers/kiwoom/mock_reconcile.py`)로 판정한다. 쓰기는 `--apply-terminal-only` +
  `KIWOOM_MOCK_US_TERMINAL_AUTO_RECONCILE_ENABLED=true`(기본 off)일 때만 일어나며, KR 게이트를 켜도
  US는 열리지 않는다(계좌·자격증명이 다르다). 🔴 지난 ET 거래일을 덮는 목록이 없으므로 지난 날짜
  행은 부재로 종결하지 않고 `unknown`(수동 검토)으로 남긴다. 🔴 US 목록에는 체결 평균가가 없어
  체결은 `deferred_fill_booking`으로 보고만 하고 부킹하지 않는다(T-P4 범위 밖).
- **제안**: (`kiwoom_mock_us`, `equity_us`)는 place 전용 제출 가능 조합이고, 승인 창은 XNYS 정규장만
  이며(프리·애프터 없음, Toss US 확장 키를 읽지 않는다) **수동 승인 전용**이다 — 자동승인·veto 어휘에
  없다. `review.order_proposals.account_mode` CHECK는 마이그레이션
  `20261116_hk4754_us_proposals`가 `'kiwoom_mock_us'`를 받는다(downgrade는 그런 행이 있으면
  거부).
- **게이트**: 주문 도구는 기존 `KIWOOM_MOCK_US_ENABLED` + US 앱키/계좌 4종 설정 + 호출별
  `dry_run`/`confirm` 이중 게이트 뒤에 있고, 대사 쓰기만 위의 US 대사 게이트 뒤에 있다. 두 게이트 모두
  기본 off이며 스케줄러 등록·호스트 allowlist·KR 경로·KRX 규칙 변경은 없다.
- **준비도**: `docs/contracts/rob-1268-us-kis-kiwoom-readiness.md`의 `us.kiwoom.mock`은 이제 일곱
  evidence 종류 모두 `PRESENT`(lane_native_evidence 충족)이며, 수명주기 verdict는 owner·재탐색
  트리거·readback 제약 때문에 여전히 `AUTO_READY_BLOCKED_BY_LIFECYCLE`이다.

### Kiwoom Live Read-Only Market Data (Stage 1)

🔴 **레포에서 주문 가능한 live 호스트 `https://api.kiwoom.com` 에 붙는 유일한 클라이언트.** 차트만 읽으며 그 외에는 아무것도 못 한다.

- **클라이언트**: `app/services/brokers/kiwoom/live_market_data.KiwoomLiveReadOnlyClient` (+ 전용 `KiwoomLiveReadOnlyAuthClient`). 🔴 `KiwoomMockClient`/`auth.KiwoomAuthClient` 를 **확장·수정하지 않으며 import 하지도 않는다** — mock 단언은 그대로다
- **비교 하니스**: `app/services/brokers/kiwoom/chart_compare.py` — mock/live 필드 대조 + KIS 프로즌 샘플 3자 판정
- **CLI**: `scripts/kiwoom_live_readonly_compare.py` (default-disabled, `--confirm-live-read` 필수)
- **런북**: `docs/runbooks/kiwoom-live-readonly-marketdata.md`

**안전 경계 (4층)**:
- **Default-disabled**: `KIWOOM_LIVE_MARKETDATA_ENABLED=false` 기본. 🔴 게이트는 **생성자가 아니라 dispatch 시점** 검사 — `from_app_settings` 우회 직접 생성도 전송 불가
- **allowlist**: api-id `ka10080/81/82/83` (차트 4종) + path `/api/dostk/chart` 만. 🔴 토큰 해석·소켓 오픈 **이전** 검사. 주문 TR(kt10000~kt10003)·계좌 TR 전부 거부
- **호스트/경로 고정 + 전송 직전 재검증**: build 후 `send` 직전 `request.url.host`·`request.url.path` **둘 다** 재확인. 🔴 `follow_redirects=False` 를 OAuth·chart 양쪽에 **명시 고정**(httpx 기본값 의존 금지 — 3xx 는 검증 통과 요청이 다른 호스트로 갈 유일한 경로)
- **계좌번호 부재 (3중)**: ① Settings live 표면은 `app_key`/`app_secret`/`base_url` **3개뿐**, `kiwoom_account_no` 없음 ② AST 가드가 신규 live 모듈에서 주문 상수·주문 모듈 import·`kiwoom_account_no`/`KIWOOM_ACCOUNT_NO` 참조를 **문자열 우회 포함** 금지 ③ 전용 env 파일에 `KIWOOM_ACCOUNT_NO` 를 넣지 않아 **프로세스 환경에 값이 아예 없음**
- 🔴 **보장 강도 = "우발 방지 + 정적 검출"**. **"구조적 불가능"이 아니다** — 계좌번호는 배포 env 파일에 여전히 존재하고 Settings 한 줄이면 도달 가능해진다. AST 가드는 **그 한 줄을 빌드 실패로 만드는 장치**다
- **자격증명**: 전용 최소 파일 `.env.kiwoom-readonly.native`(4키, ACCOUNT_NO·DATABASE_URL 없음). 🔴 `ENV_FILE=.env.prod` 금지(CLI가 파일명 `prod` 거부)
- **Redis 격리**: OAuth 토큰 캐시는 `--redis-url` 로 일회용 인스턴스 지정 — 배포 공유 캐시에 쓰지 않는다
- **공식 호출 한도 확인(2026-11-10)**: 키움 포털은 국내 실전 주문·조회 TR 각각 5회/초, 모의는 TR별 국내 1회/초·미국 1회/초, 세션 1개를 공지한다([키움 REST API 이용 안내](https://openapi.kiwoom.com/intro)). 기존 2026-08-03 mock 실측(2.0s/1.0s/0.5s OK · 0.2s/0.05s `HTTPStatusError`)은 특정 시점 측정값으로만 유지하며 공식 TR 한도를 대신하지 않는다. 운영 기본 **2.0초**는 그대로 둔다.
- **스케줄러 등록 없음** — CLI 수동 실행만. 🔴 **Stage 2(대량 수집·DB 저장)는 별도 승인**

**동일성 실측(2026-08-03, 20종목 × 일봉 600 + 5분봉 900)**: 행 커버리지 40/40 동일, 비교 셀 252,000 중 불일치 36(99.9857%) — 🔴 **전부 형성 중인 최신 봉**(장중 2초 시차)이며 **최신 봉 제외 시 100.000000%**. 상폐 `051170` 은 live 에서 1행 반환. KIS 3자 대조에서 068270 은 2026-06-03 경계로 223건 어긋나지만 **live·mock 결과가 동일**하며 원인은 수정주가 역산 **반올림 규칙 차이**(약 0.004%) — 어느 쪽이 옳은지는 `UNDETERMINED`. 함의: **Kiwoom↔KIS 과거 수정주가 완전일치 대조는 실패하므로 허용오차 필요**

### NHPLUG Mock Dispatch State Machine (Stage 2)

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

The Stage 1 account, balance, and quote reads remain on the pinned mock data host. Stage 2 adds a single order send owner in app/services/brokers/nhplug/client.py, a service-owned review.nhplug_mock_order_ledger, and manual order-list reconciliation. The full transition and evidence specification is docs/design/711-nhplug-dispatch-state-machine.md.

- **Host and account**: all data and order requests use only HTTPS moapi.nhplug.com:8443. The same client must read /n2/acctinfo and establish an acct_type=03 allowlist before dispatch. A caller-supplied allowlist enables reads only. The built request is checked again for scheme, host, port, exact order path, account number, and body before the T5 fence and send. OAuth token/revoke remain the only api.nhplug.com:8443 exception in nhplug/auth.py. Redirects and lower-layer retries are disabled.
- **Default-disabled release (decision/2026-12-02/at-nh-mock-gates-simplified)**: NHPLUG_MOCK_ENABLED exactly `true` is the only environment gate for sending, and it defaults false; the MCP surface additionally needs `NH_MOCK_MCP_ENABLED` (default false) plus per-call `dry_run=False` and `confirm=True`. The former NHPLUG_STAGE2_{KEY,TIME,DB,HOST,VENDOR}_CONFIRMED operator premise flags are retired and have no effect. B-DB, B-HOST and B-VENDOR remain design-document assumptions for recovery, not release gates. No live account, market order, schedule, or production-host data request is allowed.
- **One send per claim**: an operator or caller supplies a stable idempotency key. T1 records the immutable intent and date-independent in-flight reservation; T3 claims it conditionally; T5 commits a sending fence before the first possible application write. The body is rebuilt solely from the claimed row and compared against its database digest. A missing fence or pre-send refusal cannot send. Once fenced, every ambiguous result, exception, timeout, or process death remains sending until manual recovery makes it uncertain. A result-recording failure leaves exactly sending immediately; it never permits a second send.
- **No unsupported acceptance or rejection**: success-proof and no-order-proof code tables start empty. A response with an order number but no documented success code records uncertain and preserves the number. The sending-to-rejected transition requires a DB-listed no-order proof code, so it is unreachable while the table is empty. An uncertain row retains its reservation across trading days. The DB refuses uncertain-to-anomaly without its own number and a positive conflicting listing row; it refuses arbitrary reservation release.
- **Manual evidence and authority**: a complete all-orders listing containing the same acknowledged number and matching order attributes may promote uncertain to accepted. Other similar orders are candidates only. Filled needs a second filled-scope confirmation; cancelled and modified need our own acknowledged request and positive original-order evidence. Operator candidate binding and unresolved-risk abandonment consume a matching, one-use authorization row. The application role has SELECT only on authorization, code, and key-version tables. T14 also requires the lease-host process-death witness, elapsed grace, a complete listing, and explicit operator risk acceptance. Unknown or partial listings never prove absence.
- **B-HOST deployment (#1046)**: only the DEFAULT MCP blue/green pair mounts the host `/etc/machine-id` read-only. A lease-identity failure after T1 withdraws only the unclaimed intent; no broker send occurs, and the same-key replay rule remains intact. A read-only, one-shot T14 witness runs from the deployed image digest with `--pid=host` and no network. Different-namespace death proof fails closed: it needs the scanner in the kernel initial PID namespace, equal to the inode measured on the host, and an exact read of every `/proc/*/ns/pid` link; a sibling container, a different namespace, or one unreadable link is neither verified nor proven. Under default container security other users' links are unreadable, so that proof stays unavailable until the operator decides witness privileges. No T14 transition CLI exists, and the witness alone never releases an uncertain reservation. See `docs/runbooks/nhplug-mock-smoke.md`.
- **Identity and uniqueness**: all retained key versions are checked before account binding writes. The account reference stays stable across rotation. The order-number UNIQUE premise is exactly account reference plus trading day plus broker order number; this vendor premise (B-VENDOR) stays an unverified assumption and is not a release gate. Intent, claim, fence, and evidence columns are protected by DB constraints and transition triggers. Service code is the only normal ledger writer.
- **MCP surface (#849)**: `app/mcp_server/tooling/orders_nh_mock_variants.py` declares nine `nh_mock_*` tools (preview/place/modify/cancel, order history/detail, positions, orderable cash, reconcile). They register only in the DEFAULT profile when `NH_MOCK_MCP_ENABLED=true` (default false); no live profile, lane allowlist, or TradingCodex profile lists them. Every check lives in `app/services/nhplug_mock/operations.py` (design actor O): limit-only grammar (the exact string "limit" plus a positive integer price) before any network or DB access, exact `dry_run`/`confirm`, a required idempotency key, `NHPLUG_MOCK_ENABLED`, credentials by key name, the retained key registry, and a fresh `/n2/acctinfo` acct_type=03 check before T1. Modify and cancel need a same-day place/modify row this ledger dispatched whose broker number is bound, plus a complete all-scope listing that still shows the order open; `amend_scope` comes from that listing. The one send site is `_dispatch_new_intent` calling the #711 dispatcher, and the caller answer is read back from the durable row. History, detail, and reconcile report empty or incomplete listings as unknown. `nh_mock_reconcile_orders` defaults to a read-only dry run; its confirmed run does V recovery, T9b, candidate recording, and T11/T12 through the ledger service and never sends. Reconcile answers `reconciled` only when every targeted row (sending/uncertain plus bound rows) is resolved; an incomplete scope or unverified bound row is `unknown`, otherwise any row left sending/uncertain is `partial` (some resolved) or `uncertain` (none); with none unresolved, an `anomaly` or `requires_manual_review` row is `needs_review` and is never counted as resolved; all with `success=false` and the rows named (#942). The dry run predicts the same words in `would_be_status` and says `verification_pending`, never `reconciled`, while bound or listed rows still need the confirmed ledger checks. Order detail on an incomplete all-scope listing is `success=false`, `status=unknown`, `reason=order_listing_incomplete`. Static guard and mutant tests: `tests/services/brokers/nhplug/test_static_guard.py`, `tests/services/nhplug_mock/test_nh_mock_mutants.py`, `tests/services/nhplug_mock/test_nh_mock_status_honesty.py`.
- **Existing Stage 1 boundary**: the vendor nhplug SDK and NHPLUG_BASE_URL/NHPLUG_AUTH_URL overrides remain forbidden. The old read smoke is still limited to its operator-created three-key file, and the live same-key risk remains. No mock order smoke is run by spawned builders or testers; after merge the operator or the AT design session performs it (operator decision 2026-11-29, `decision/2026-11-29/at-nh-mock-smoke-design-session`).

### 토스증권 Open API (ROB-529)

**Toss 종료 주문 부기 (hk 11172)**: 기본 꺼짐인 `TOSS_ORDER_DONE_BOOKING_ENABLED`를 켜면 기존 원장 수신 토큰으로 인증한 `POST /trading/api/execution-ledger/toss/orders/done`이 `order_id`와 `FILL`·`CANCELED` 이벤트만 받는다.
API 프로세스는 최대 100건을 주문별로 중복 없이 받아 5초·15초·60초 간격으로 한 번에 한 주문씩 기존 대사 커널을 호출하며 체결 근거는 Toss REST에서만 얻는다.
해당 주문의 이상 행 복구와 제안 단계 반영은 수행하고 전체 브로커 순회는 건너뛰며, 미완료 주문과 외부 주문 발견은 기존 폴러가 계속 맡는다.

**종료 상태 전용 (hk 4179)**: `scripts.toss_live_auto_reconcile --apply-terminal-only`는 기본 false인 `TOSS_TERMINAL_AUTO_RECONCILE_ENABLED` 하나로 Toss 원장의 증거 기반 만료·취소·거절만 반영하고 체결 부기는 보류한다. 자동 체결·저널·실현손익은 기존 두 플래그 게이트 뒤에 남으며, 브로커 주문·정정·취소 경로는 바뀌지 않는다 (운영자 결정 `decision/2026-11-12/at-b02-reconcile-and-3792` 항목 2). dry-run에서 닫을 행이 있으면 경고와 exit 3이다.
terminal-only는 기존 분류·전처리·scan과 같은 `limit` 상한과 취소 요청·교체 행 처리를 쓰고 체결 부기만 보류한다. 사람이 봐야 할 행(`requires_manual_review`·미확인 행·체결 보류)은 CLI에서 경고와 exit 3이고, 실행 실패나 불완전(커널 `success=false`·행 `error`·잘린 scan·sweep/projection 실패·batch 빌드 오류)은 exit 4이며 DAG에서 단계 실패가 된다. 전체 `--apply`에서 `booked` 행은 정상 부기이므로 clean이다.
**공통 증거 경계 (hk 4541/4606)**: `full`·`terminal_only` 모두에서 브로커 증거는 종결 전이·체결 부기 전 한 지점에서 `classify_toss_evidence_boundary`(`app/mcp_server/tooling/toss_live_evidence.py`, 어휘는 `evidence_boundary.py`)로 `usable`/`contradictory`/`incomplete`로 분류된다. `contradictory` = 기록된 양수 체결(행 `filled_qty` 또는 in-effect `execution_ledger`의 주문-동일성 일치 행, `execution_ledger/recorded_fills.recorded_fill_qty_for_order`) 대 브로커 무체결 종결 증거(verdict `none`/`expired`); `incomplete` = 결측·음수·비유한·정수 필수 시장(Toss KR)의 비정수 수량, 비정상 가격, 또는 무체결 종결 판정에 실린 양수 `filledQuantity`. `contradictory`/`incomplete` 증거는 행과 proposal rung을 절대 닫지 않는다 — 행은 열린 채 `reason_code` `evidence_contradiction`/`evidence_incomplete`와 수동 검토 표시로 남고(비-dry-run은 `last_reconcile_error`에만 사유를 기록해 재scan에서 다시 보인다), 부분 체결 행은 `full`의 기존 fill 경로로만 닫힌다(`terminal_only`에서는 deferred 유지). `usable` 증거의 동작은 모드별 기존 그대로다.
**체결 부기 원자성 (hk 6288)**: 비-dry-run 체결 부기는 원장 행 하나를 `FOR UPDATE SKIP LOCKED`(`TossLiveOrderLedgerService.lock_row_for_booking`)로 잡고, 잠금 안에서 다시 읽은 `filled_qty`·`journal_id`·`status` 로 delta 를 정한다. `trades` 저장·매수 저널 생성/연결·매도 FIFO 청산·`execution_ledger` upsert·진척 갱신은 그 한 트랜잭션이고 `update_reconcile_outcome` 의 commit 이 유일한 commit 이라, 중간에 죽은 패스는 그 행에 아무것도 남기지 않는다. 호출자 `db` 를 받은 `_save_order_fill`·`_link_journal_to_fill` 은 오류를 삼키지 않고 올려 부기 전체가 롤백되며(`db` 없는 호출자는 기존대로 로그 후 계속), 부기 트랜잭션에서 난 일시적 DB 오류(연결 무효화·SQLSTATE 08 계열·`40001`·`40P01`·`55P03`·`57014`·연결 풀 대기 초과·소켓 오류)는 `TossBookingRetryableError` 로 재시도 가능(`deferred_transient_retryable`, 행은 열린 채 `last_reconcile_error` 만)이고, 그 밖의 오류는 기존 분류(anomaly)다. 이 분류를 부기 블록 밖의 DB 오류로 넓히지 않는다. 잠긴 행은 기다리지 않고 `skipped_row_locked`(다음 패스가 부기), delta 는 브로커 누적 수량을 원장 열 소수 8자리로 반올림해 계산한다. 커밋된 진척보다 뒤인 증거는 `noop_stale_evidence`, 스캔 뒤 다른 패스가 행을 열린 상태(`accepted`·`pending`·`partial`) 밖으로 옮겼고 새 체결이 없으면 `noop_terminal` 이며 셋 다 부기·진척 갱신을 하지 않는다. 단 `noop_stale_evidence` 에서 다른 패스가 행을 옮기지 않았으면(스캔 값 = 잠금 값, 브로커가 기록보다 적게 보고) `requires_manual_review`·`evidence_contradiction` 을 붙이고 `last_reconcile_error` 만 기록한다. 잠금 순서는 호출자의 제안 잠금(auto-veto) → 원장 행(try-lock) → 저널 행(`created_at`, `id`)이고, 원장 행 잠금 안에서는 rung 투영과 네트워크 호출을 하지 않는다. 브로커가 확인한 체결은 원장 행 잠금을 잡기 전에 별도 제안 트랜잭션에서 rung 에 투영하며, 부기가 실패해도 그 투영은 유지된다. 제안 잠금을 보유한 auto-veto 호출은 `project_proposal_rungs=False` 로 repair·sweep·행별 투영을 모두 건너뛴다. `toss_reconcile_orders_impl(deadline_monotonic=…)`(기본 없음)은 행 사이에서만 확인해 남은 수를 `deadline.rows_left` 로 보고하며, 폴러는 패스 시작 +240초를 넘긴다. 🔴 부기 단계를 별도 commit 으로 나누거나 try-lock 을 대기 잠금으로 바꾸지 마라(`tests/mcp_server/tooling/test_toss_booking_concurrency_db.py`). 같은 주문의 추가 체결분 규칙은 ROB-407 절의 「나눠 체결된 주문의 추가 체결분 부기(hk 11176)」를 따른다.

토스증권 Open API(`https://openapi.tossinvest.com`, OAuth2 Client Credentials, REST-only) 기반 KR/US **live** 브로커 + 시세·종목마스터·환율·캘린더 데이터 소스. 모의투자 없음(live 단일).

- **파킹 제안 계좌 (#765)**: proposer는 read-only `toss_proposal_accounts`의 broker-listed account sequence 중 의도한 하나를 top-level `broker_account_id`로 명시한다. 설정·rationale·이전 제안에서 자동 채우지 않는다. Toss 파킹 meter는 명시값이 설정된 holdings reader의 sequence와 정확히 같고 broker account list에 정확히 1건 존재한 뒤에만 holdings를 읽는다. NULL/비정규형은 `account_identity_unavailable`, 다른 설정 계좌는 `account_identity_mismatch`, broker list 부재/중복은 `account_identity_unknown`, 계좌 조회 실패는 `account_lookup_failed`로 수동 카드다. 다계좌도 암묵 선택하지 않는다. 비파킹 제안은 이 검사 밖이다.

- **클라이언트**: `app/services/brokers/toss/` — `transport.py`(host allowlist `openapi.tossinvest.com` + **https 강제**, 3xx 거부), `auth.TossOAuthTokenManager`(OAuth, **client당 유효 토큰 1개**라 Redis 공유+단일비행+failed-token double-check, ROB-262 패턴; [공식 인증 문서](https://developers.tossinvest.com/docs/auth), 2026-11-10 확인), `rate_limiter`(`TOSS_RATE_LIMITER_BACKEND=local` 기본의 프로세스 전역 싱글톤; `redis` opt-in은 client-id fingerprint별 원자 슬라이딩 윈도 공유, 장애 시 local로 fail-closed 강등; 현행 공식 ORDER 한도는 기본·09:00–09:10 모두 10TPS([Rate Limits](https://developers.tossinvest.com/docs), 2026-11-10 확인). 앱 로컬 ORDER 한도는 기본 6TPS, KST 09:00–09:10에는 3TPS), `errors.parse_toss_response`(envelope + non-json typed), `client.TossReadClient`(read + place/modify/cancel)
- **토큰 무효화 (hk 4307)**: KIS 만료 응답과 Toss gatewayd 401은 실패한 요청의 토큰이 Redis 현재 값과 일치할 때만 원자적으로 삭제한다. Toss gatewayd는 삭제 후 ensure 및 제한 시간 재확인을 수행하며 직접 발급하지 않는다.
- **주문 MCP 도구**: `app/mcp_server/tooling/orders_toss_variants.py` — `toss_preview/place/modify/cancel_order`, `toss_get_order_history/positions/orderable_cash` (account_mode `toss_live`). dry_run+confirm 이중 게이트, 손실매도 가드, opposite-pending 사전검사, `clientOrderId` 멱등
- **레저**: `review.toss_live_order_ledger` (`app/services/toss_live_order_ledger_service.py`, accepted-only + `record_send` 멱등 replay) + `toss_reconcile_orders`(단건 상세 fill-evidence, ROB-395/407 패턴)
- **데이터 소스**: 환율 `exchange_rate_service`(토스 primary+폴백, midRate), 종목 마스터+시총 `toss_symbol_master_service`(gap-fill only — 기존 source 있으면 skip), warnings 가드 `warnings_guard`(LIQUIDATION 매수만 차단·매도 면제), 캔들 `market_data/toss_ohlcv`(1m/5m/15m/30m toss-first 페이지네이션, 1h는 DB hourly), 캘린더 `brokers/toss/market_calendar`(NXT/데이마켓)
- **CLI/런북**: `scripts/toss_live_smoke.py`(preflight/order-test/confirm), `docs/runbooks/toss-live-smoke.md`, `toss-live-order-reconcile.md`, `toss-symbol-master-sync.md`
- **ROB-651 (P6-A)**: `toss_preview_order`가 정규화(tick-snap) 이후 `approval_hash`(self-contained 토큰, TTL 5분) + `approval_expires_at`를 반환. `toss_place_order(approval_hash=...)`는 자기 파라미터로 canonical을 재계산해 불일치/만료 시 fail-closed(`error_code` + `diff`). 롤아웃 `TOSS_APPROVAL_HASH_MODE ∈ {off,optional,warn,required}`(기본 `optional`, 백컴팻). `clientOrderId`는 uuid4 → 결정적 `tossp6-<sha16>(canonical|거래일salt|rung)` 멱등키(KR=KST/US=ET 거래일; 같은 거래일 동일주문 dedupe, 익일 신규). 같은 날 진짜 동일 두 번째 주문은 `rung` discriminator로 분리. 컬럼: `review.toss_live_order_ledger.approval_hash`(digest). 공유경로(KIS/Upbit)는 ROB-653 P6-B.
- **ROB-653 (P6-B)**: `place_order` (KIS/Upbit 공통) 및 `kis_live_place_order` 에 `approval_hash` + `rung` 가드를 적용. KIS 주문은 실서버 전송 전 `review.order_send_intents` 테이블에 `idempotency_key`를 선점(reserve)하여 로컬 double-send 중복을 fail-closed로 차단(crypto/Upbit은 Upbit `identifier` 파라미터로 broker-side 멱등 처리). 롤아웃 `ORDER_APPROVAL_HASH_MODE ∈ {off,optional,warn,required}` (기본 `optional`). 컬럼: `review.kis_live_order_ledger` 및 `review.live_order_ledger` 에 `approval_hash` 및 `idempotency_key` 추가.

**안전 경계 / env 게이트 (모두 default off)**:
- `TOSS_API_ENABLED` — 마스터 게이트. 미설정 시 read 클라이언트도 `TossApiDisabled`
- `TOSS_API_CLIENT_ID` / `TOSS_API_CLIENT_SECRET` — 운영 secret(repo commit 금지)
- `TOSS_LIVE_ORDER_MUTATIONS_ENABLED` — 실주문(place/modify/cancel) **및** 보유 routable/orderable/isTradeable 표면(ROB-549)을 함께 arm. live-smoke 클리어 전까지 false
- **KR 주문은 계좌 "투자자지시 거래소 = 통합(SOR)" 설정 필수** (아니면 422 `investor-exchange-not-integrated`)
- ⚠️ `opposite-pending-order-exists`: 동일 종목 반대방향 대기주문 거부 → 매수+매도 래더 동시 거치 불가
- warnings TaskIQ task(`warnings.toss.sync`)는 **scheduleless** 출고(설계 세션이 Prefect 등록); disabled 시 graceful skip


## 유지 규약

새 기능·안전 경계·계약을 추가하거나 변경할 때에는 관련 분야 계약을 같은 PR에서 갱신하고, 필요하면 루트 `AGENTS.md`의 최소 하드룰과 「계약 찾아보기」 표도 함께 갱신한다.

### 수동 계좌 가치 스냅샷과 기간 성과 (hk 3800)

`scripts/account_value_snapshot.py`는 허용된 조회 메서드만 노출하는 broker view를
사용하며 기본은 미리보기다. `--commit`은 서비스 레이어를 통해 계좌 전체와 각 시장의
불변 일별 관측 또는 운영자 외부 흐름을 추가한다. 계좌·시장·날짜 중복은 기존 행을
바꾸지 않고 CLI는 `already_present`와 실제 저장된 행을 표시한다. 외부 흐름은 운영자가
`--flow-id` UUID를 지정해 재시도 시 재사용한다. 같은 ID의 다른 내용은 거부하고,
동일 금액의 별도 흐름은 다른 ID를 쓴다. 잘못된 흐름은 원래 날짜의 반대 금액과
새 UUID로 상쇄한 뒤 필요한 정정 흐름을 별도 UUID로 추가한다. 보유 수량·가격 출처와 시각·통화별 현금·환율 출처와 시각·미측정 사유를
보존한다. 새 writer·CLI는 주문 모듈을 직접 import하지 않지만 기존 KIS 읽기 클라이언트의
전이 import에는 주문 전송 관련 모듈이 있다. 설정된 계좌 식별자와 자격증명으로 프로세스
안에서 HMAC 지문을 만들며 원문은 저장·출력하지 않는다. 지문이 바뀌면 별개 시리즈다.
계좌 전체의 `series_break`는 보고 기간 안의 지문 변경만 표시한다. 이전 지문 변경으로
원장의 물리 계좌 귀속이 불확실한 시장 행은 미측정이다(운영자 #408205). 지문이 없으면
`account_identity_unknown`이다.
Toss는 응답의 계좌 목록에서 확인한 `TOSS_API_ACCOUNT_SEQ`와 `SECRET_KEY`에서 `account-value-fingerprint:toss`로 도메인 분리한 HMAC 키로 새 시리즈를 시작한다. 기존 `identity_unknown` 행은 그대로이며, 주문 가능액 `cashBuyingPower`로 예수금을 입증할 수 없으므로 현금은 미측정이다.

KIS 보유 관측(hk 4882): reader는 `fetch_my_stocks_with_completion` 하나만 추가로
허용된 broker view 메서드로 읽는다. 반환 `complete`가 true이고 파싱에 실패한
행이 0일 때만 관측이 완전하다 — 페이지 상한 도달·API 예외·invalid 행·수량 필드가
없거나 음수라 필터가 조용히 버린 행이 있으면 complete는 false이고
`holdings_completeness_unknown`이 남는다. `fetch_my_stocks` 자체의 동작은 다른
호출자에게 그대로다. KIS US 현금은 `inquire_overseas_margin`의
선택 인자 `include_field_presence`로 브로커가 외화예수금 필드를 실제로 파싱
가능하게 내려줬는지 구분한다. 여러 국가에서 USD 행을 반환하면 미국 USD 행이
정확히 하나일 때만 채택하며, 유효한 `frcr_dncl_amt1` 또는 `frcr_dncl_amt_2`를
Decimal로 읽는다. 증명된 0만 현금 0이고 결측·파싱 불가는 `cash_unknown`으로 남는다.
같은 `include_field_presence=True` 모드에서 일반주문가능금액 `frcr_gnrl_ord_psbl_amt`도 유한한 Decimal 또는 None으로 읽고, 명시된 0을 포함해 파싱에 성공한 경우에만 `frcr_gnrl_ord_psbl_amt_present`를 true로 둔다.
Upbit `KRW` 계정 행은 원화 현금이다. crypto 일봉 수집 대상은 활성 KRW 유니버스와
현재 잔고(잠긴 수량 포함)가 있고 거래소 목록에서 확인된 Upbit KRW 마켓의 합집합이다.
잔고나 마켓 목록 조회가 실패하면 활성 유니버스만 동기화한다. 결손 마크는 스냅샷의
`mark_unknown`에 남으므로 미확인 가격을 채우는 fail-open은 없다.
US 보유 마크는 `public.us_candles_1d`에서 가장 최근 종료된 XNYS 세션 날짜(UTC)의
행을 읽으며 정확히 1행일 때만 사용하고 한 행 안의 소스를 섞지 않는다 — 0행이거나
여러 행이면 `mark_unknown`이다. `us_candles_1d` 일봉 수집 대상은 활성
`us_symbol_universe`와 현재 보유 심볼(KIS US 잔고 + 수동 보유)의 union이다 —
활성 유니버스에 없는 보유 심볼은 KIS 잔고 행의 거래소 코드 또는 유니버스 행의
거래소 필드(비활성 행 포함)로 해소될 때만 추가된다.

외부 흐름 입력 완전성 확인은 아래 hk 4282/3817 규약에 따라 별도 기록한다. 잘못된 확인은 원본을 바꾸지 않고 추가 전용 철회 기록으로 무효화한다.

`scripts/account_value_report.py`는 수동 기간 조회다. 계좌 행은 KRW 환산 보유 전체와
현금을 Modified Dietz로 평가한다. 외부 입출금은 별도 기록하고 기간 전체 입력을
`--flows-complete`로 확인하지 않으면 수익률은 미측정이다. 계좌 내부 환전은 외부 흐름이
아니다. 날짜 누락·시각을 모르는 경계일 흐름·환율 근거 누락·양수가 아닌 분모는
미측정이다. 시장 행은 현금을 배분하지 않는 `holdings_only`다. 운영자 결정 #407716에
따라 종목·일별 수량 변화와 `execution_ledger_in_effect()`의 authoritative 순체결이
모두 일치할 때만 체결 금액·수수료를 해당 시장의 흐름으로 쓴다. 🔴 순수량 일치는
브로커 앱에서 발생한 미기록 당일 왕복까지 검출하지 못한다. 이 한계 때문에 시장
성과가 실제와 다를 수 있으며 원장이 완전하다는 일반적 증거로 쓰지 않는다.
불일치·누락 수수료는 미측정이다. KR 기준은 069500 종가, crypto 기준은 현금 0%;
VOO는 조정종가 출처 혼합으로 배당 포함 총수익을 입증할 수 없어 unknown이다.
sleeve는 기존 book의 기간 귀속 손익을 해당 기간의 변하지 않은 예산으로 나눈 별도
basis를 쓰며 예산을 실제 현금으로 간주하지 않는다. 스케줄러·MCP 도구·주문 연결은 없다.

일별 계좌 가치 스냅샷 DAG 제안(`deploy/dagu/at-daily/at-account-value-snapshot.yaml`, 런북 `docs/runbooks/account-value-snapshot-daily.md`)이 있으나 **등록되지 않았다** — 레포는 어떤 스케줄러도 등록하지 않는다.

retro/v1 `retro_scoreboard` 읽기(hk 3817): `app/services/account_value/retro_scoreboard.py`의
`read_retro_scoreboard(session, **params)`가 위 기간 성과 로더를 `RetroScoreboardResponse`
(`contracts/retro/v1/openapi.yaml`)로 투영한다. `flows_complete`는 서버 측 사실일 뿐이며
인자·헤더·요청 필드로 선언할 수 없다. 운영자는 `account_value_snapshot.py --confirm-flows ACCOUNT START END CONFIRMED_BY REASON`으로 정확한 KST 날짜 범위를 미리 보고(ACCOUNT는 `kis`·`toss`·`upbit` 또는 내부 계좌 키이며 이름은 스냅샷 작성자와 같은 키로 해석되고, 알 수 없는 이름이나 식별자를 확인할 수 없는 계좌는 기록 전에 실패한다) `--commit`으로 추가 전용 확인을 기록한다. 별칭(`kis`·`toss`·`upbit`)은 매 실행마다 다시 해석되므로 미리보기와 `--commit` 사이에 다른 계좌를 가리킬 수 있어 계좌를 고정해야 할 때는 두 실행 모두 내부 계좌 키를 쓰고, 잘못 기록된 확인은 `--revoke-confirmation`으로 철회한다. 확인을 잘못 기록했다면 `--revoke-confirmation ID REVOKED_BY REASON`으로 별도의 `review.account_flow_confirmation_revocations` 행을 추가한다(기본 preview, `--commit` 시 기록). 원 확인 행은 수정·삭제하지 않으며 각 확인은 한 번만 철회할 수 있다. 철회된 확인은 기간 커버리지 계산에서 제외된다. 날짜마다 해당 날짜를 덮는 최신 유효 확인이 있어야 하고, 그 확인 뒤 생성된 해당 날짜의 흐름이 있으면 재확인 전까지 미측정이다. 확인이 전체 기간을 덮지 못하거나 오래되면 `flows_not_confirmed`다. 확인은 이후 흐름 입력을 막지 않는다. 확인 또는 철회 표를 읽을 수 없으면 기존 degrade 규칙대로 `flows_complete=false`다. 수동 보고서의 `--flows-complete`는 기존처럼 조회별 운영자 확인이다. 계좌·sleeve 식별은 불투명한
`ref_` 키드 다이제스트(서버 `SECRET_KEY` HMAC)뿐이고 금액·수익률은 정확한 decimal 문자열이다. `REPEATABLE READ READ ONLY`
트랜잭션과 문장 timeout 안에서만 읽으며 스냅샷·흐름 writer를 import하거나 호출하지 않는다.
HTTP route는 hk 3818의 `/trading/api/retro/v1`이 제공한다(MCP·분석 계약). 운영자 CLI 출력은 바뀌지 않았다.

### KIS US 오래된 DAY 주문 수동 추론 종료 (hk 4178)

`scripts/expire_kis_us_rows_by_inference.py`는 기본 preview이며 브로커에 접속하지 않는다. `kis`/`kis_live`/`us`의 open 주문만 대상으로 한다. 조건 (a) open 소유 상태, (b) 저장된 `order_kind`가 limit/market이고 KIS US 송신이 `ORD_DVSN` 00/01만 사용하며 ROB-671 이력 범주가 `us_day_order`, (c) 접수 시각과 미국 거래일 종료 상한 판독 및 경과, (d) 그 종료 후 90일 초과, (e) 같은 미국 거래일의 동일 주문 체결 0, (f) 접수~종료의 KIS live US 동일 종목 체결 0, (g) 해당 구간을 덮고 종료 이후 끝난 성공·커밋 KIS execution-ledger 대사 실행 모두 통과해야 한다. 격리된 체결은 제외하며 판독 불가는 실패다. (d) 통과는 (c) 통과를 함의하며 둘은 각각 보고한다.

종료 상한은 `us_trading_day_window`의 종료(뉴욕 20:00, DST 반영)다. 입증된 DAY 주문의 보수적 상한이며 브로커 만료 계약이 아니다. 정확한 decision ref, actor, reason, preview 적격 집합과 같은 최대 45개 ID가 있어야 커밋한다. 주문 행 잠금 뒤 커밋 직전에 모든 조건을 다시 읽고 적격 집합이 달라지면 전체 롤백한다. 체결 원장 쓰기는 잠그지 않는다. 마지막 재검사부터 커밋까지 도착한 체결은 수용된 경합 위험이며, 90일이 지난 DAY 주문의 이런 체결은 모순 증거다. preview의 `inference_checks`는 추론 감사에 연결된 주문의 이후 in-effect 모순 체결을 읽기 전용으로 표시한다(판독 불가는 unknown). #1112 선례처럼 원본 체결 기록과 추론 마커를 보존한다. 레저의 상세와 불변 감사 행에 `expiry_basis=inference`, `expiry_caveat=no_broker_original`, 결정·규칙·조건 사실을 남긴다. fill·journal·PnL 쓰기와 스케줄 연결은 없다. 마이그레이션 배포와 운영 레버 실행은 설계 세션이 맡는다. 기존 decision ref와 증거 조건을 적용한다. 절차: `docs/runbooks/kis-us-inference-expiry.md`.

### KIS 국내 선물 읽기 (hk 5938)

`app.services.kis_futures_read.view.open_futures_view`는 기본 비활성인
`KIS_FUTURES_READ_ENABLED`가 정확히 `true`일 때만 KIS 클라이언트를 지연 생성해
읽기 메서드 네 개와 `close`만 노출한다. 게이트는 토큰 발급·조회 및 마스터 다운로드
전에도 확인한다. 이 표면에는 MCP 도구·스케줄러·주문 전송이 없다. KIS 기존 인증·
속도 제한을 쓰며 모의 요청은 공식 VTS 호스트에만 보낸다. 계좌번호는 별도로 지정한
선물 계좌 8자리이며 상품코드는 `03`이다. 주식 계좌를 자동 대체하지 않는다.
모의 읽기(hk 6022)는 선물옵션 계좌 전용 `KIS_FUTURES_MOCK_APP_KEY`·
`KIS_FUTURES_MOCK_APP_SECRET`과 `kis_futures_mock:<host>:<fp16>` 토큰 네임스페이스만
쓰고, 주식 모의 자격증명·토큰 네임스페이스로 대체하지 않는다. 키가 없으면
클라이언트 생성 시 env 이름만 담은 `FuturesMockCredentialsMissing` 으로 거부한다.

잔고는 `CTFO6118R`/`VTFO6118R`의 `output1` 포지션과 `output2` 합계를 읽고
연속조회가 끝나지 않으면 결과를 거부한다. 총자산은 `CTRP6550R`/`VTRP6550R`,
주문가능은 `TTTO5105R`/`VTTO5105R`이다. 모의 총자산 ID는 공식 샘플의 V-prefix
변환을 따른다. 근거: [KIS 선물옵션 예제](https://github.com/koreainvestment/open-trading-api/blob/main/examples_user/domestic_futureoption/domestic_futureoption_functions.py),
[공통 TR 변환](https://github.com/koreainvestment/open-trading-api/blob/main/examples_user/kis_auth.py),
[잔고 필드](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_futureoption/inquire_balance/chk_inquire_balance.py),
[총자산 필드](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_futureoption/inquire_deposit/chk_inquire_deposit.py),
[주문가능 필드](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_futureoption/inquire_psbl_order/chk_inquire_psbl_order.py).
지수 선물옵션 마스터는 [공식 샘플](https://github.com/koreainvestment/open-trading-api/blob/main/stocks_info/domestic_index_future_code.py)의
`fo_idx_code_mts.mst.zip`을 TLS 검증과 redirect 거부로 읽는다.

운영자 수동 확인: 선물옵션 계좌 전용 `KIS_FUTURES_MOCK_APP_KEY`·
`KIS_FUTURES_MOCK_APP_SECRET`과 별도의 `KIS_FUTURES_MOCK_ACCOUNT_NO`를
설정하고 `KIS_FUTURES_READ_ENABLED=true`로 `uv run python -m scripts.kis_futures_read`를
실행한다. `--symbol`, `--side`, `--price`, `--order-type`은 선택적인 주문가능
조회 입력이며 `--symbol` 지정 시 `--price`가 필수다. 주문을 만들지 않는다. 출력은 계좌를 마스킹하고 금액·수량을 정확한
10진 문자열로 표시한다. 누락·판독 실패·조회 실패는 `null`과 사유로 표시한다.
모의 계좌 실조회는 배포 뒤 운영자가 수행한다.

### Binance USD-M TREND-TSMOM live pilot P4 (hk 7393)

   hk 7393 P4 예외는 `decision/2026-11-29/at-live-pilots-approved` 및
   `decision/2026-11-29/at-live-pilot-p4-build-before-ready`에 따른 별도 Binance USD-M
   러너에 한정한다. 구현과 병합은 계정 준비 전에 가능하며, 실행은 USD-M 계정 및 키 권한·
   readiness 통과와 기본 off `BINANCE_USDM_LIVE_PILOT_ENABLED`(정확히 `"true"`) 및
   실행별 `--confirm`을 요구한다. 주문은 `fapi.binance.com`에만 보내며
   `api.binance.com`은 키 권한 조회와 hk 8924 체결 수집기의 서명 GET
   `/api/v3/account`·`/api/v3/myTrades`만 허용한다.
   P4 잠금 상수는 진입 목표 120 USDT(체결 확인 중단선 126 USDT)·UTC일 순손실 중단 100 USDT·잠금 최대 포지션 4(기본 실행 포지션 한도 2)이고 one-way·isolated·1x·LIMIT IOC·종료일은 그대로다(운영자 결정 `decision/2026-12-03/at-live-pilot-caps-stage1`, 이전 60/63/50 USDT·기본 1포지션에서 상향).

`scripts/binance_p4_reconcile_report.py`는 P4 BTCUSDT 진입 저널, Binance 조회 증거, 비용 및 평가 공백을 Markdown과 JSON으로 보고한다.
`scripts/binance_p4_reconcile_report.py`는 과거 봉으로 계산한 가정 청산과 Upbit 보유분을 합산한 BTC 노출도 표시하며, 거래소 요청은 GET만 사용한다.

`python -m scripts.binance_usdm_live_pilot {readiness,run-once,manage-only,status,kill,reconcile} --confirm`
is a manual invocation. The gate requires the exact process environment value
`BINANCE_USDM_LIVE_PILOT_ENABLED=true`. The account must pass the USD-M account
read, futures API key permission, one-way position mode, and isolated 1x for
BTCUSDT, ETHUSDT, SOLUSDT and XRPUSDT. Set the expected SHA-256 of the USD-M
account alias in `BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT`. The read-only
readiness command also requires positive available USDT. Credentials come
from process settings. The Dagu copy is unregistered.

Each entry and exit uses LIMIT IOC against a fresh REST book. Buy prices
are capped at ask × 1.002 and sell prices are floored at bid × 0.998, rounded
inward to the exchange tick and intersected with the mark-price band.
Both the book timestamp and elapsed request time
must be within two seconds at send. Entry sizing uses the 120 USDT order target
(P4's own locked cap; the shared TREND 60 USDT leg cap is unchanged) with the existing 2% sizing buffer. Query-order evidence supplies actual
executed notional and distinguishes zero and partial IOC fills. The 126 USDT
threshold only detects an overfill and halts further entries for that run.
There is at most one POST per invocation. An IOC is never retried at a worse
price in the same tick. UTC-day net realized income includes trading P&L, fees,
and funding. At or below -100 USDT the runner refuses entry. The locked maximum is four positions. The runtime limit defaults to two and
`BINANCE_USDM_LIVE_PILOT_POSITION_LIMIT` accepts values 1 through 4 (stage 1, `decision/2026-12-03/at-live-pilot-caps-stage1`). Entry authority ends at 2027-01-01 00:00 UTC. Exits use
reduce-only, including management after expiry.

Postgres serializes invocations and commits an append-only claim under the
client order ID before any POST. An unresolved claim is never resent. An
account exposure mismatch blocks sends. The kill command latches entry off
for the fingerprint, while the management path can still submit exits.

The runner checks regular and conditional algo orders account-wide for entries. An exit checks for conflicting orders on its own symbol. A committed
exit decision remains due until flat. Each new exit attempt follows terminal
evidence for prior attempts and a new account position read. Time and expiry
exits do not depend on historical candles. To recover a claim without sending
an order, use `reconcile --claim <client-order-id> --confirm`. Only exact
terminal query-order evidence resolves the claim. The runner queries after
the order ACK and records the terminal status, executed quantity, update time
and canonical JSON response SHA-256 in the outcome. If query retention
expires before terminal evidence is persisted, the claim remains unresolved
for operator review. There is no automatic absence-based resolution. A local pre-dispatch refusal
or an explicit Binance timestamp or signature rejection is recorded separately
as zero exposure. An ambiguous POST or order lookup remains unresolved.

Provision a private, durable, operator-owned mode-0700 directory on the pilot
host and set `BINANCE_USDM_LIVE_PILOT_RECEIPT_DIR` to that same directory for
every command using the journal. The runner commits a reservation, then a
dispatch marker under the original DB lease before POST. An authoritative
later lease can close a reservation that never committed a dispatch marker.
For a proven refusal after marking dispatch, the runner fsyncs an
account-and-claim-bound receipt before attempting the journal outcome.
If the DB is busy, retain the directory and run `reconcile --claim <id> --confirm`
on the same pilot host. The next trading tick also imports eligible receipts
under the journal lease before checking unresolved claims. A bare Binance
`-2013` cannot clear a marked dispatch. A kill latches entry off and reports
outstanding earlier entry claims separately.
Incomplete holding assessments are recorded and block entries for that run.

### Mock signal fan-out (hk 7314)

`python -m scripts.mock_signal_fanout` records one immutable UUID, product,
session, symbol, side, strategy, observation time and exact reference price.
`fan-out <uuid> --dry-run` reads the signal and reports route eligibility without
writing or contacting a broker. A route marked eligible still runs the native
account, session and order checks at confirmation. Confirm requires
`--confirm --quantity <shares> --price <limit>`, runs manually, and uses the
existing mock-only Kiwoom KR/US, KIS and NH place handlers. Existing env and
per-call confirmation gates apply. Initial equity routing is regular-session
only.

Alpaca Paper (equities and crypto) and Binance Spot/Futures Demo stay in shadow
in this increment.
`bind-batch` links an existing entry by exact venue, account reference and client
order ID after validating its product, symbol, side and strategy. The existing
batch runners produce those journal rows independently. `show` returns one
signal with per-account children and reads current native evidence by exact
journal key. It reports reference and fill currencies and computes a delta
only when they match. Missing evidence stays null.

The append-only review tables grant `at_app` SELECT and INSERT when that role
exists. Downgrade holds exclusive locks and refuses to drop populated tables.
The first confirmation fixes quantity and limit price for all its routes.
After the account lock where applicable, the CLI rechecks the current session
before committing each route claim. Only the claim winner may call the handler.
The claim stores native lookup keys, allowing `show` to recover an exact
ledger match after interruption. An ambiguous or absent match requires native
ledger review. Re-running confirmation skips existing claims.

Kiwoom uses its native shared-account lock. The CLI serializes KIS and NH by
configured account and leaves reconciliation to the native service. It
derives the account reference from the account number and application signing
secret. A unique claim per signal and route protects retries after account
configuration or signing-secret changes. The CLI addresses one configured
account per native route.
### TradingView alert → mock order bridge (hk 7442)

운영자 결정 `decision/2026-11-30/at-unattended-pilots` §3. 기록된 TradingView
alert(hk 7406의 record-only ingest)가 mock 등록 전략이면 기존 mock 실행 경로로
주문 최대 1건을 만든다. 수동 CLI `python -m scripts.tv_mock_bridge {plan,run,status,reconcile}`
만 존재하고 스케줄러 연결은 없다.

- **게이트**: `TV_MOCK_BRIDGE_ENABLED`가 정확히 `true` AND 호출별 `--confirm`
  (`confirm=True`) AND 기존 venue 게이트(`MOCK_STRATEGY_ENABLED` +
  `BINANCE_SPOT_DEMO_ENABLED`/`BINANCE_FUTURES_DEMO_ENABLED`/`ALPACA_PAPER_CRYPTO_ENABLED`,
  또는 alpaca_paper의 `MOCK_STRATEGY_US_ENABLED` +
  `ALPACA_PAPER_AUTOMATED_SUBMIT_ENABLED`)가 전부 필요하다. 브리지 게이트는
  DB·네트워크 접근 전에 거부한다.
- **레지스트리**: `config/tv_mock_bridge_registry.yaml`은 설계 세션이 PR로 편집하는
  명시적 strategy→venue/symbol/side/size 매핑이며 `extra="forbid"` pydantic 검증을
  거친다. 미등록 strategy 또는 symbol은 기록만 한다(`unregistered`). 전략별
  `max_orders`·주문 크기는 `app/services/tv_mock_bridge.py`의 `LOCKED_LIMITS`
  천장을 넘을 수 없고 `assert_limits_locked`이 로드 시 거부한다. 같은 venue·계좌의
  원장 잠금 안에서 전략 한도 확인과 주문 계획 기록을 수행한다. 주문 청구 직전에
  조회한 참조 가격으로 수량과 명목 상한을 모두 확인한다. Alpaca 주식은 지연될 수 있는
  Yahoo 공개 시세를 사용하며, 시장가 체결 금액은 참조 가격 상한과 다를 수 있다.
  배포 레지스트리는 비어 있고 명시된 경로만 실행한다. Binance 선물은 기존 어댑터의
  숏 진입만 허용하며 레지스트리의 `account_ref`가 기존 게이트가 검증한 demo 자격 증명
  fingerprint와 일치해야 한다. 해당 계좌·심볼의 포지션 또는 미체결 주문이 있으면
  주문 청구 전에 거부한다. TREND의 기존 계좌 격리와 실행 경로를 유지한다.
  Spot과 Alpaca는 buy/sell만 허용한다. migration 0.
- **한 번 송신·멱등**: `client_order_id`는 7406 멱등키 `signal_id`의 deterministic
  digest(`tvmb-<sha256[:24]>`)이고, `review.mock_strategy_orders`의 커밋된
  `planned→sending` CAS만 POST 권한이다. 재전달된 alert의 청구된 행은
  `replayed`다. 계획만 기록된 행은 경로와 계좌가 일치할 때 저장된 수량으로 다시 검증한다.
  `reconcile --signal-id`는 원장에 결속된 모의 계좌에서 client ID를 조회하고 검증된
  증거만 기록한다. 미발견·불확실 결과로 재송신 권한을 부여하지 않는다. alert를 주문으로
  보내지 않는 `plan`은 읽기 전용이다.
- **경계**: 허용 venue는 `alpaca_paper`·`alpaca_paper_crypto`·
  `binance_spot_demo`·`binance_futures_demo`뿐이며, 브리지는 라이브
  브로커·주문 모듈을 import하지 않는다 —
  `tests/services/tv_mock_bridge/test_tv_mock_bridge_static_guard.py`가 AST import 허용 목록으로
  고정하고 `tests/services/brokers/binance/test_audit_no_signed_endpoints.py`의
  ALLOWED_LEGACY_FILES에 문자열 참조로만 등록된다. mock 체결은 경로 증거이지
  체결 품질 증거가 아니다. `exit_due_at` 없는 단발 주문이며 자동 청산·롤오버는
  없다. 테스트: `tests/services/tv_mock_bridge/`.

### KIS live NXT 파일럿 P2 (hk 7373, hk 7466)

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

운영자 결정 `decision/2026-11-29/at-live-pilots-approved`의 첫 증분은
`EXCG_ID_DVSN_CD=NXT`로만 주문·취소한다. KRX 애프터마켓은
`unsupported_by_documented_api`다. 일반 KIS MCP 주문은 기존 자동 라우팅을 사용한다.

- `python -m scripts.kis_live_p2_nxt run-once --session nxt_pre --symbol 005930`는
  dry-run이다. 전송은 기본 off `KIS_LIVE_P2_NXT_ENABLED="true"`와 호출별 `--confirm`
  뒤에서 기존 KIS 승인 해시, 주문 의도 예약, 매수 경고와 손실매도 가드를 사용한다.
  `status`와 `kill`은 공유 PostgreSQL journal을 사용한다. Dagu 사본은 미등록이다.
- 고정 종목은 `decision/2026-11-30/at-p2-symbols-and-cap`에 따라
  005930·000270·000660·005380·012450·035420·042700·068270·105560·373220이다.
  유효한 NXT 호가와 실행 시점의 적격 증거가 필요하며, `nxt_eligible`이 아닌 종목은
  거부한다.
  KST 날짜와 종목 순서 홀짝으로 매수 최우선 bid/ask를 교대한다. 매도는 매수 체결 증거가
  입증한 수량 전부에 대응하는 최우선 bid 지정가다. 1,500,000원/주, KST 일 20주문,
  비용 반영 손실 200,000원, 2026-12-31 종료를 적용한다. 종목·가격 상한 변경은
  운영자 결정 `decision/2026-11-30/at-p2-symbols-and-cap`에 따른다.
- **주문 수량 (hk 8217, `decision/2026-12-03/at-live-pilot-caps-stage1`)**: 매수 수량은
  `kis_live_p2_limits.p2_order_quantity` = max(1, floor(1,000,000원 / 지정가)) 정수 주이다.
  주당 1,500,000원 이하의 종목은 그 한도 안에서 최소 1주라서 1,158,000원인 종목은 1주,
  50,000원인 종목은 20주다. 수량은 claim 페이로드(`quantity`)에 기록되고 저널 admission이
  규칙과 대조하며(`ValueError`), 매도 claim은 그 매수 체결의 수량과 정확히 같아야 한다.
  수량 필드가 없는 옛 이벤트는 1주로 읽는다. 같은 수량이 전 경로 — KIS 주문·취소 본문과 디스패치 검사
  (단 매수 수량=notional 규칙 검사는 신규 주문 경로에만 적용하고, 청구한 주문의 취소 디스패치는 이 검사로
  막지 않으므로 hk 8217 이전 1주 청구도 취소할 수 있다), `ord_qty`·`tot_ccld_qty`·`cnc_cfrm_qty`·`rjct_qty`·
  `tot_ccld_amt`(체결가×수량) 증거 대조, Toss 주문 수량·`filledQuantity`·`filledAmount`, 원장
  귀속(`quantity`) — 가 같은 수량을 쓴다. 증거가 청구 수량과 어긋나면(부분 체결 포함) 종결로 읽지 않고
  미확정으로 남아 새 주문을 막는다. 브로커 증거가 남은 미체결 수량 없는 부분 체결(체결 수량 k·주문
  수량 N, 다가격 체결 포함)을 증명하면 저널 규칙은 그대로 미확정이고, 기존 미확정 알림 경로로 한
  청구당 한 번 알린다(주문을 보내지 않는다).
  체결 비용 예약은 체결 금액 × (0.015% + 매도 0.20%) 올림에 틱 × 수량을 더하고, `gross_realized_pnl`은
  (매도가 − 매수가) × 수량이다. 일일 손실 한도(200,000원)와 전역 킬 손익(`pilot_safety.journal_pnl`)은 이 값을 쓴다.
- **claim 출처와 봉투 (hk 8457)**: 공유 저널의 claim payload 는 `origin`(`p2_runner`|`e1`)을 싣고, 키가 없는 claim(기존 행 포함)은 `p2_runner` 다. 그 밖의 값은 쓰기 전에 거부한다. 고정 종목 목록(`kis_live_p2_limits.P2_SYMBOLS`, 러너도 같은 상수를 읽는다)·종료일 2026-12-31·NXT 세션·매수의 신규 주문 창(세션 개장 ~ 종료 15분 전)은 러너가 아니라 `PilotJournal.claim` 의 승인 단계에서 모든 출처에 대해, 쓰기 전에 검사한다. 매도 claim 의 `entry_signal_id` 는 같은 출처의 열린 진입이어야 한다. 러너의 열린 진입 판정·자동 청산·취소 컷오프·복구·비용 갱신은 자기 출처(`p2_runner`)의 claim 에만 작동하고, 다른 출처의 미결 leg 는 `pending_on_other_origin` 으로 보고만 한다. 다른 출처의 열린 진입도 기존 한 포지션 규칙으로 새 P2 매수를 막는다(상한 공유). 러너는 `origin` 키를 쓰지 않으므로 P2 만 있는 저널에서의 동작은 바이트 동일하다.
- 신규 주문 종료는 프리 08:35, 애프터 19:45 KST다. 확인된 주문번호의 잔량 취소는
  프리 08:45, 애프터 19:55 KST 전에 보낸다. claim당 주문·취소는 각각 한 번이다.
  일별 조회는 명시 종료 헤더까지 읽고, 응답을 잃은 주문은 종목·방향·수량·가격·NXT·
  claim 시각에 맞는 단일 주문만 확인한다. 미확정이면 저널과 운영자 알림에 남기며
  새 주문을 차단한다. 단일 후보가 있어도 KIS 원장에 이미 저장된 파일럿 signal과
  주문 식별자가 독립적으로 일치해야 귀속한다. 확인이 없으면 미확정 상태를 유지한다.
  KIS 복구는 미확정 사유가 바뀌면 `unresolved` 이벤트를 추가한다. 같은 청구·사유의 Telegram
  알림은 한 번만 시도한다. 발송에 실패하거나 중단되면 이후 조회에서도 미확인으로 보고하며 재시도하지
  않는다. 발송 확인 행은 주문 상태와 활동 조회에서 제외한다. 이미 기록한 주문 관측보다 오래된
  관측은 쓰지 않는다.
  같은 계좌의 KST 주문일로 완전 조회하며 취소 컷오프 전에도 제한된 간격으로 재조회한다.
  공유 저널의 계좌 참조가 다른 설정은 거부한다. 운영자 조작은 status와 kill이다.
- hk 7436: 러너는 KIS 확인 실행 동안 공유 Redis 키 `kis:p2:active`(TTL, 반복마다
  갱신)를 세우고, `session_minutes_collector.collect`는 그 플래그가 서 있으면 KIS
  읽기를 호출당 1.1초 간격으로 페이싱한다. Redis 미응답은 페이싱 없음으로
  degrade한다. 페이싱 실행이 DAG `timeout_sec` 안에 맞지 않는 한계는 후속
  hk 7440(예약·데드라인·지연 페어 설계)이 소유한다.
- 기존 매수 상한이 최우선 ask 진입을 막으면 호가, 마지막 체결가, 차단 사유를
  `blocked_by_buy_ceiling` 관측으로 기록한다. 주문 claim이나 일 한도를 소비하지 않는다.
- 저널의 모든 호가·주문·응답·체결·취소 이벤트는 signal ID에 묶인다. 체결은 양성
  브로커 증거가 있어야 기록한다. 정확한 체결시각 미확인은 `[unverified]`다.
  비용은 거래대금 × (0.015% + 매도 0.20%) 원 단위 올림에 1틱을 더해 예약한다.
  확인된 fee/tax는 별도 기록하고 예약액과 실측 합계 중 큰 값을 적용한다.
- **운영자 증언 종결 lever (hk 7444)**: `python -m scripts.kis_live_p2_nxt resolve
  --claim <id> --decision-ref <hk doc key> [--commit]`. 닫힌 allowlist 하나
  (`app/services/kis_live_p2_resolve.ALLOWED_DECISION_REFS`:
  `p2-20261130-nxt_pre-000270-buy` ↔ `decision/2026-11-30/at-p2-000270-not-accepted`)에만
  동작하며, `--commit`이 저널 API(`PilotJournal.resolve_unaccepted_claim`, 같은 writer 락
  안에서 판정)로 `rejected`(zero fill) 종결 이벤트를 `decision_ref`·actor·reason과 함께
  추가한다. 거부 조건은 claim 없음·미허용 id·다른 doc key·`unresolved` 아님·브로커 주문
  증거(ack/cancel/fill/cost)·다른 종결 이벤트이며 모두 쓰기 0이다. 두 번째 commit은
  `already_resolved` no-op이다. commit에는 `KIS_LIVE_P2_NXT_ENABLED="true"`가 필요하고
  `--commit`이 명시 확인이다. 이것은 일반 부재 규칙이 아니며 recovery·재송신·dispatch는
  바뀌지 않는다.

- **레벨 플랜 선택 (hk 8213)**: `run-once --level-plan-id <id>`(`--symbol`과 둘 중 하나)는 `kr_nxt` 레벨 플랜의 가장 최근 버전에서 진입 종목만 고른다. 플랜은 활성·매수·라이브 계정·미만료이고 고정 종목 안에 있어야 하며, 아니면 어떤 네트워크·Redis·저널 쓰기보다 먼저 닫힌 사유(`plan_not_active` 등)로 거부한다. 가격·목표·손절·상한·세션·저널·게이트·손실매도 가드는 그대로다. 매수 claim payload에만 `level_plan_*` 출처 키(요청 id, 플랜 id·버전·배치·점수 회차)가 더해지고, 매도 claim에는 없다.

### P2 NXT 파일럿 Toss 주문 경로 (hk 7435)

   hk 7435의 Toss 경로(`--broker toss`)는 같은 pilot·같은 저널·같은 상한이며 추가로
   기본 off `KIS_LIVE_P2_NXT_TOSS_ENABLED="true"`가 필요하고 `nxt_pre`만 허용한다
   (Toss 통합 애프터마켓은 KRX·NXT 합집합이라 NXT 체결을 보장할 수 없다).

`python -m scripts.kis_live_p2_nxt run-once --broker toss --session nxt_pre --symbol 005930`은
같은 pilot의 주문만 Toss로 보내 KIS 주문 예산을 공유하지 않게 한다. `--broker`를 생략하면
KIS 경로이며 KIS 동작·claim payload는 바뀌지 않는다. 구현은
`app/services/kis_live_p2_toss_adapter.py`(주문)·`kis_live_p2_toss_recovery.py`(증거)이고,
runner·저널·CLI는 위 KIS 절과 공유한다.

- **게이트**: 기존 `KIS_LIVE_P2_NXT_ENABLED`와 별도의 `KIS_LIVE_P2_NXT_TOSS_ENABLED`가 모두
  정확히 `"true"`이고 실행별 `--confirm`이 있어야 하며, 기존 Toss 게이트
  (`TOSS_API_ENABLED`·`TOSS_LIVE_ORDER_MUTATIONS_ENABLED`)도 그대로 적용된다.
  `TOSS_API_ACCOUNT_SEQ`를 명시해야 하며 계좌 참조는 Toss 클라이언트 식별자와 계좌 순번의
  `SECRET_KEY` HMAC이다. 송신 hook은 그 요청이 실제로 싣는 계좌(`PRE_SEND_ACCOUNT`)가 고정
  순번인지 확인한다.
- 🔴 **세션**: Toss KR 주문은 통합(SOR) 경로뿐이고 주문 요청에 거래소 필드가 없다. Toss Open
  API 1.2.31 `IntegratedHour`는 `preMarket`을 "프리마켓 (NXT 접속매매)", `afterMarket`을
  "KRX·NXT 애프터마켓의 합집합"으로 정의한다. 그래서 `nxt_pre`만 허용하고 `nxt_after`는
  dry-run·confirm 모두 네트워크·DB 전에 `session_unsupported_for_broker`로 거부하며, 저널도
  Toss claim의 `nxt_pre` 외 세션을 거부한다. 체결 시각(`execution.filledAt`)이 프리마켓
  종료(08:50) 전이면 `venue="NXT"`, 아니면 `integrated_unverified`로 기록한다.
- **동일하게 유지**: 위 P2 주문 수량 규칙(`p2_order_quantity`), 위 P2 고정 종목, 세션 창·신규/취소 컷오프, 일 손실·일 주문 상한,
  kill, 저널 선기록 claim과 송신 직전 재확인, 한 실행 한 왕복, 불명확 시 재송신 없음. 호가·세션·
  적격 읽기는 KIS 경로와 같다(KIS `NX` 호가가 유일한 NXT 전용 호가다).
- **주문**: `toss_preview_order`의 `approval_hash`로 `_toss_place_order_impl`에 claim 수량의 정수 주
  지정가를 보낸다. clientOrderId는 ROB-651 `derive_client_order_id`(rung = signal id)로 결정적이며
  claim에 먼저 기록되고 미리보기의 id와 같아야 한다(다르거나 호가 단위 보정이 있으면 미송신).
  손실매도 가드·반대방향 대기 검사·경고 가드·`toss_live_order_ledger` accepted-only 기록은
  기존 Toss 도구 그대로이며 체결 부기는 `toss_reconcile`이 한다. pre-send hook은 한 번만
  claim하고 두 번째 HTTP 시도(429·토큰 재발급 재시도)를 거부한다. 재시도가 일어난 송신은 첫 응답
  상태를 알 수 없으므로 불명확으로 남고 clientOrderId 조회로 복구한다. 재시도 없이 Toss가 400·401·
  403·404·422로 답한 경우만 미생성 증거이고 408·409·429·5xx·전송 오류는 불명확으로 남는다.
- **증거**: ACK는 Toss `orderId`와 claim의 clientOrderId를 함께 기록한다. 응답을 잃으면 그 날의
  OPEN 전체와 CLOSED 전 페이지에서 claim의 clientOrderId를 가진 주문이 정확히 하나이고
  종목·방향·지정가·수량·접수 시각이 claim과 맞을 때만 묶는다. 종결은 주문 상세의 FILLED(체결
  claim 수량 전부, 평균가 정수·지정가 이내, `filledAmount` = 평균가 × 수량)·CANCELED·REJECTED(체결 0)만 인정하고 그 밖은 unresolved다.
  브로커 증거가 남은 미체결 수량 없는 부분 체결(체결 수량 k·주문 수량 N)을 증명하면 종결로
  기록하지 않고 미확정으로 남으며 기존 미확정 알림 경로로 한 청구당 한 번 알린다.
  미체결은 신규 컷오프 뒤·취소 컷오프 전에 한 번만 취소한다. 수수료·세금은 주문 상세의
  `commission`·`tax`를 broker_reported로 쓴다. 판독으로 묶은 주문은 ledger에 accepted-only로
  기록한다. 체결은 그 주문의 `toss_live_order_ledger` 행이 확인되거나 기록된 뒤에만 저널에
  `filled`로 남기고, 실패하면 `ledger_binding_failed`로 unresolved(알림)이며 다음 패스가 다시
  묶는다. 원주문이 `REPLACED`면 Toss 계약이 취소 후 상태와 대체 주문의 증거를 정하지 않으므로
  대체 주문을 증거로 읽지 않고 `original_order_replaced`로 unresolved(운영자 대사)이다.
- **공유 저널**: 같은 표·같은 일 주문/손실 상한·kill·한 포지션을 두 경로가 함께 쓴다. claim의
  `broker`(없으면 KIS)로 계좌 바인딩을 경로별로 검사하고, 청산은 진입한 경로로만 할 수 있다
  (`open_position_on_other_broker`). 다른 경로의 미결 claim은 그 경로로 다시 실행해야 한다
  (`pending_on_other_broker`). 스케줄 등록 없음.

## Bithumb P5 라이브 주문 파일럿 (hk 7392)

   hk 7392의 운영자 결정(`decision/2026-11-29/at-bithumb-pilot`)은 2026-12-31 KST까지 수동
   Bithumb P5만 허용한다. `BITHUMB_LIVE_PILOT_ENABLED`의 정확한 `"true"`와 호출별
   `--confirm`이 필요하며 주문당 10,000 KRW, KST 일일 20건·실현손실 10,000 KRW 상한을
   고정한다. `small-exec`은 일반 지정가 또는 `post_only` 지정가를 허용하며 매도는 보유 수량
   이내다. 라이브 프로브는 최우선 매수호가보다 5% 이상 낮은 `post_only` 지정가 매수만 허용하며,
   최초 계좌 검증과 ACK 및 주문 식별자가 일치하는 조회를 근거로 취소한다. 취소 전에
   체결되면 증거로 기록하고 동일 상한에 반영한다. 영속 claim 없이 송신하지 않으며 불명확한
   주문·취소는 조회만 한다.

- 권한은 `decision/2026-11-29/at-bithumb-pilot`과 hk 7392의 프로브 체결 허용 후속 결정에
  따른다. 2026-12-31 KST까지 `python -m scripts.bithumb_live_pilot` 수동 실행만 허용한다.
  기본 드라이런이며 주문은 `BITHUMB_LIVE_PILOT_ENABLED=true`와 `--confirm`이 모두 필요하다.
  스케줄 등록은 없다.
- 주문당 10,000 KRW 명목, KST 하루 20건, 일일 파일럿 실현손실 10,000 KRW를 상한으로 둔다.
  KRW-BTC·KRW-ETH·KRW-XRP 또는 이미 보유한 KRW 마켓에서만 지정가 주문을 허용하고,
  매도 가능 수량과 미수정 KRW 평단은 계좌에서 검증한다. 주문 전에는 수수료를 포함한
  최대 손실을 예약하며 체결 후 조회 증거로 보수적으로 정산한다.
- `lifecycle-probe MARKET PRICE QUANTITY`는 최우선 매수호가보다 최소 5% 낮은
  post-only 매수를 접수한다. 최초 계좌 검증과 ACK 및 주문 식별자가 일치하는 조회를 근거로
  미완료 주문에 취소를 한 번 접수한다. 먼저 들어온 체결은 `filled_before_cancel`로 기록한다.
  `small-exec MARKET PRICE QUANTITY --side bid|ask [--post-only]`는 일반 지정가 또는
  post-only 지정가 주문 한 건을 접수한다.
- `status`는 기록을 출력한다. `status --refresh`는 미결 주문의 브로커 상태를 조회하고,
  terminal 증거가 없으면 다음 갱신까지 미결 및 신규 송신 차단을 유지한다.
  `kill --confirm`은 저널에 영구 중지 이벤트를 추가한다. 조회는 가능하다.
- `review.bithumb_pilot_events`는 append-only이며 새 주문 건수·미결 판단의 권한자다.
  단일 advisory lock 아래 claim을 커밋한 뒤 그 UUID를 `client_order_id`로 송신한다.
  미확정 주문·취소에는 재송신 권한이 없다. 주문 조회는 누적 체결 및 수수료 증거를 제공하고
  Private v2 myOrder 프레임은 독립 관측으로 남긴다.
  HTTP 404 `order_not_found`는 조회 시 주문을 찾지 못했다는 뜻이다. 미확정 claim은
  주문의 종료 상태나 주문 부재와 미송신을 함께 입증하는 증거가 확인될 때까지 미결로 유지한다.
  프로세스가 주문 송신 전에 중단됐음을 입증하는 영속 단계는 후속 검토 항목이다.
  해당 claim의 `POST /v2/orders` 응답이 HTTP 400 `invalid_price`,
  주문 방향과 일치하는 `invalid_price_<side>` 또는 `under_price_limit_<side>`,
  혹은 HTTP 401 `out_of_scope`이면 미접수 거절로 종료한다. 이 claim은 일일 주문 한도에 남는다.
- JWT는 settings에서 받은 키로 서명한다. REST는 `api.bithumb.com`, Private v2 WS는
  `ws-api.bithumb.com` 고정이며 리디렉션은 거부한다. hk 7391 조회 클라이언트가
  선행 머지되면 중복 인증·조회 코드를 통합한다.

## KIS US 주간거래 라이브 파일럿 P6 (hk 7422)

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

운영자 결정 `decision/2026-11-30/at-p6-us-daymarket`(파일럿 규칙은
`decision/2026-11-29/at-live-pilots-approved`; 종목·가격 상한 확대는
`decision/2026-11-30/at-p6-symbols-and-cap`)은 수동 러너
`python -m scripts.kis_us_daymarket_pilot {readiness,run-once,status,kill}`만 허용한다.
`run-once`는 기본 dry-run이며 송신에는 기본 off `KIS_US_DAYMARKET_PILOT_ENABLED`의 정확한
`"true"`와 실행별 `--confirm`이 모두 필요하다. `readiness`(계좌 참조·USD 주문가능금액·세션 창·
호가)와 `status`는 읽기 전용이고, `kill`은 공유 저널에 영구 중지 이벤트를 추가한다.
스케줄 연결은 없고 `deploy/dagu/at-kis-us-daymarket-pilot/`는 미등록 미리보기 사본이다.

- **잠금 상수** (`app/services/kis_us_daymarket_pilot/limits.py`, CLI·env로 바꿀 수 없음):
  NVDA·SPLG·QQQ·SMH·AMD·AAPL·MSFT·TSLA·META·AVGO(운영자 결정 `decision/2026-11-30/at-p6-symbols-and-cap`),
  매수 지정가 주문당 floor(1,500 USD / 지정가) 정수 주, 주당 1,500 USD 이하이면 최소 1주
  (운영자 결정 `decision/2026-12-03/at-live-pilot-caps-stage1`, hk 8217), KST 일 20주문, 수수료 포함 일 실현손실
  200 USD, 2026-12-31 종료. `assert_limits_locked`가 네트워크·DB 전에 독립 리터럴과 대조한다.
  매도 청산은 매수 상한에 막히지 않으며 그 진입이 입증한 수량과 기존 손실매도 가드를 그대로 적용한다.
  매수 claim은 청산 슬롯이 남아 있고 두 다리 예약 비용을 더해도 손실 한도에 닿지 않을 때만
  허용한다. hk 7561부터 열린 포지션마다 자기 청산 슬롯 하나와 진입가 기준 매도 다리 예약
  비용을 따로 잡는다(오늘 주문 수 + 새 매수 + 그 청산 + 열린 포지션 수 ≤ 20). 매도 claim(첫
  시도와 재시도 모두)은 이 KST 날짜에 아직 청산을 시도하지 않은 다른 열린 포지션마다 슬롯 하나를
  남길 때만 허용한다(`exit_slot_reserved`). 비용은 다리당 체결 금액(가격 × 수량)의 0.25 %, 매도 규제 수수료 0.01 %(최소 0.02 USD),
  1틱 0.01 USD × 수량을 센트 단위 올림으로 예약하고 브로커가 보고한 수수료(체결 전체 합계)와 큰 값을 쓴다.
  매수 admission의 손실 투영도 새 매수의 두 다리와 열린 포지션 청산 다리의 수량을 반영한다.
- **세션 창**: Toss US 달력의 `dayMarket` 창과 같은 KST 날짜의 10:00–17:30의 교집합이다.
  [KIS 공지 10943](https://securities.koreainvestment.com/main/customer/notice/Notice.jsp?cmd=TF04ga060002&num=10943)에
  따르면 2026-12-07 개편 후 겨울 주간 주문과 블루오션 시세는 KST 10:00–18:00,
  Nasdaq TotalView는 11:00–18:00이다. P6의 10:00–17:30은 공지된 겨울 주문 창 안의 파일럿 상한이다.
  달력을 읽지 못하거나 교집합이 없으면 주문하지 않는다. 진입 매수는 창 종료 30분 전까지만
  보내고 미체결 진입은 종료 20분 전에 취소해, 체결된 진입이 청산을 보낼 시간을 남긴다.
  청산 매도는 종료 15분 전까지 보내고 미체결 청산은 종료 5분 전부터 취소한다. 창이 닫힌
  뒤에는 취소도 보내지 않는다.
- **KIS 표면** (`app/services/brokers/kis/overseas_daytime.py`, 공식 샘플
  https://github.com/koreainvestment/open-trading-api `examples_llm/overseas_stock/`
  `daytime_order`·`daytime_order_rvsecncl`·`inquire_asking_price`): 주문
  `POST /uapi/overseas-stock/v1/trading/daytime-order` TR `TTTS6036U`/`TTTS6037U`,
  `ORD_DVSN="00"`, `ORD_SVR_DVSN_CD="0"`. 취소 `daytime-order-rvsecncl` TR `TTTS6038U`
  `RVSE_CNCL_DVSN_CD="02"`. 호가 `HHDFS76200100` EXCD `BAQ`/`BAY`/`BAA`
  (`pbid1`/`pask1`/`vbid1`/`vask1`). 기존 live `KISClient` 위에서만 동작하고 모의 클라이언트는
  요청 전에 거부한다. 호스트 allowlist는 바뀌지 않았다. 송신은 재시도 없이 한 번이다.
  `rt_cd="0"`과 주문번호가 있어야 accepted, 송신 경계가 미생성을 증명할 때만 rejected, 그 밖은
  unknown이다.
  KIS 공지는 주간 주문의 실제 집행처를 현지 브로커의 SOR가 결정한다고 안내한다.
  [개편 전 공개 API 샘플 `f098dc73`](https://github.com/koreainvestment/open-trading-api/tree/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/examples_llm/overseas_stock)에는
  별도 SOR 지정 필드가 없다. 이 샘플과 공지만으로 P6 주문 TR의 SOR 적용 여부나
  `BAQ` 호가가 Nasdaq 야간장 시세인지 확인할 수 없다(hk 8609).
- **심볼 정규화와 거래소**: DB 기준 점 구분 심볼을 유지하고 표기 변환은
  `app/core/symbol.py`만 쓴다. 거래소는 기존 `get_us_exchange_by_symbol` 조회를 그대로 쓰며,
  지원 거래소를 확인할 수 없는 종목은 거부한다.
- **한 라운드**: 계좌 보유 조회가 성공하면(실패는 거부) 보유량과 무관하게 최우선 매수호가로
  floor(1,500 USD / 지정가) 주 지정가 매수하고(보유분이 있어도 추가 매수 가능, 조회한 기존 보유량은
  주문 크기에 쓰이지 않고 claim 페이로드도 바뀌지 않는다), 체결되면 그 저널 수량 전부를 최우선 매도호가
  지정가로 매도한다. 계좌의 기존 보유분은 팔지 않으며 파일럿 진입가 아래로도 팔지 않는다.
  기존 손실매도 가드는 계좌 평단(기존 보유 포함)으로 판정하므로 평단이 높으면 청산이 막힐 수 있고,
  그때는 청산을 강행하지 않고 `position_report`에 `blocked_by_loss_sell_guard`와 청산가·계좌 평단·진입가·
  수량을 남긴다. 부분 체결 뒤의 취소 등 수량이 청구와 맞지 않는 증거는 종결로 읽지 않고
  미확정으로 둔다. 남은 미체결 수량 없는 부분 체결(k/N)은 종결로 기록하지 않고 미확정으로 두며,
  한 청구당 한 번 `position_report` 이벤트(사유 `partial_fill_unresolved`, 심볼·체결 수량 k·주문
  수량 N)로 알린다. USD 주문가능금액은 정규화된 미국 증거금 행의
  `frcr_gnrl_ord_psbl_amt`이며 0·누락·모호한 행은 미확인으로 주문하지 않는다. 매도는 기존
  `evaluate_sell_price_guards`(평단×1.01 하한·시장성 띠)를 그대로 통과하고 파일럿 진입가 미만으로는
  보내지 않으며(라운드 손실을 두 다리 비용으로 묶는다), 가드·진입가·호가 불가로 막히면 청산
  마감까지 다시 읽고 그래도 막히면 보내지 않는다. 매도는 기존 보호 수량 lease를 송신 동안 잡고
  `release_live_sell_lease_preserving_outcome`으로 풀어 송신 결과를 보존한다. 체결된
  진입을 청산하지 못하면 숨기지 않고 `position_report` 이벤트와 `position_carried`(종료 코드 2)로
  보고한다. 매도 보유량 조회 또는 보호 수량 lease 평가가 실패해도 해당 사유를 이 방식으로
  보고한다. 신규 주문의 송신 직전 훅에서 claim 또는 주문 창·게이트 검사에 막히면
  사유와 함께 `new_order_blocked`를 반환한다. 매도라면 `position_report`도 남기며 종료 코드는 2다.
  훅을 호출하기 전에 토큰 준비 등에서 실패한 매도는 미송신으로 분류하고 포지션을 보고한다.
  미체결 주문은 창 종료 전에 취소한다.
- **종목별 분리 (hk 7561)**: 열린 파일럿 포지션은 종목마다 최대 하나다. 다른 종목에 열린
  포지션이 있을 때의 매수는 기본 off `KIS_US_DAYMARKET_PILOT_MULTI_POSITION_ENABLED`(정확히
  `"true"`)가 필요하다(꺼져 있으면 `other_symbol_position_open`). 이 상태를 이해하는 리더가 롤백
  대상이 된 뒤에만 설계 세션이 켠다. hk 7561 이전 러너는 둘 이상의 열린 종목을 읽지 못한다.
  `run-once --symbol S`는
  S의 주문·포지션만 관리하고 다른 종목의 이월 포지션은 관리하지 않으며(그 종목의 호가·가드도
  읽지 않는다) 출력 `other_open_positions`로만 알린다. 이월 청산은 그 종목의 `run-once`가 다음
  세션에 같은 가드로 보낸다. S에 포지션이 없으면 S의 진입을 모든 상한 안에서 평가한다. 다른
  종목의 미결 주문(중단된 실행이 남긴 것)은 증거만 한 번 읽어 종결 증거가 있으면 기록하고, 취소는
  보내지 않으며 기다리지 않는다. 여전히 한 번에 주문 하나라서 새 claim을 막으므로, S가 평탄하면
  `recovery_required`(종료 코드 2)와 소유 종목·`recover_with`·`cancel_deadline`을 내고, S에 포지션이
  있으면 `position_carried`(`exit_blocked_by_pending_order`)로 보고한다. `cancel_deadline`은 그 주문이
  claim된 창의 `window_closes`에서 계산하고 `cancel_deadline_state`(`pending`·`elapsed`·`unknown`)를 함께
  낸다. 같은 종결 증거를 두 실행이 기록하면 두 번째는 아무것도 쓰지 않는다(모순된 증거는 계속 거부).
  소유 실행의 취소 claim이나 취소 ACK가 다른 실행이 먼저 기록한 종결 증거에 막히면, 소유 실행은 그
  종결 결과를 읽어 그대로 진행하고(체결이면 청산, 아니면 `entry_not_filled`) 취소를 더 보내지 않는다.
  실행은 자기가 보내거나 복구한 주문의 기록된 결과로만 끝나며 한 호출에서 두 번째 라운드를 시작하지
  않는다. 창이 없는 날 S에 포지션이 있으면 `position_carried`(`no_day_market_window`)로 보고한다. 진입이 보내지지 않으면 그 이유를
  닫힌 코드로 `review.kis_us_daymarket_pilot_entry_blocks` 행(이벤트 저널 밖이라 주문 수·미결에 들지
  않고 hk 7561 이전 러너도 읽지 않는다)과 출력 `reason`에 남긴다:
  `no_day_market_window`·`entry_window_closed`·`killed`·`daily_loss_limit`·`pilot_period_ended`·
  `holdings_unreadable`·`book_unreadable`·`book_crossed_or_empty`·
  `price_above_cap`·`usd_orderable_unknown`·`usd_orderable_unreadable`·`insufficient_usd`·
  `pending_order`·`unresolved_order`, 그리고 claim 거부 코드(`exit_slot_reserved`·`loss_projection`·
  `daily_order_limit`·`open_position_in_symbol`·`other_symbol_position_open`·
  `window_closed_at_dispatch`·`gate_off_at_dispatch` 등). 미지원 세션,
  자금 0, 호가 없음, 브로커 거부(`buy_rejected`), 미체결(`entry_not_filled`)은 서로 다른 결과다.
  같은 종목에 열린 파일럿 진입이 둘이면 저널이 계좌와 어긋난 것이므로 모든 진행을 멈춘다.
- **저널** (`review.kis_us_daymarket_pilot_events`, 마이그레이션
  `20261130_hk7422_kis_us_daymarket`): append-only이며 UPDATE·DELETE·TRUNCATE는 트리거가
  모든 역할에 거부한다. `at_app`은 조건부 SELECT·INSERT만 받는다. downgrade는 행이 있으면
  거부한다. 단일 advisory lock 아래에서 claim을 커밋한 뒤 그 `signal_id`(클라이언트 주문 키)로
  한 번 송신한다. `uq_kis_us_daymarket_once`가 signal당 claim·취소 claim을 하나로 묶는다.
  결과 불명 송신은 재송신하지 않고 pending으로 남아 모든 새 claim을 막는다. 저널의 계좌 참조와
  다른 설정은 거부한다. 마이그레이션 `20261130_hk7561_p6_entry_block`은 이벤트 저널을 바꾸지 않고
  insert-only `review.kis_us_daymarket_pilot_entry_blocks`(같은 UPDATE·DELETE·TRUNCATE 거부 트리거,
  `at_app` 조건부 SELECT·INSERT)를 더하며, downgrade는 그 행이 있으면 거부한다.
- **증거와 원장**: 체결은 기존 해외 일별 주문 조회(TTTS3035R)의 해당 주문번호·종목 한 행으로만
  기록하며 조회 실패는 미확정이다. accepted 주문은 `review.live_order_ledger`의 서비스 writer
  (`_save_live_order_ledger`, `strategy=kis_us_daymarket_pilot_p6`, `idempotency_key=signal_id`)로
  기록되고, 체결·저널·실현손익은 기존 evidence-first `live_reconcile_orders`만 부킹한다.
  [unverified] 주간거래 주문이 TTTS3035R에 나타나는 형태와 호가 `dhms`의 시간대는 첫 운영자
  실행에서 확인한다.

- **레벨 플랜 선택 (hk 8213)**: `run-once --level-plan-id <id>`(`--symbol`과 둘 중 하나)는 `us_day` 레벨 플랜의 가장 최근 버전에서 진입 종목만 고른다. 플랜은 활성·매수·라이브 계정·미만료이고 고정 종목 안에 있어야 하며, 아니면 창 조회(네트워크)와 저널 쓰기보다 먼저 닫힌 사유로 거부한다. 플랜의 가격·목표·손절은 쓰지 않으며 주문 상한·창·저널·가드는 그대로다. 매수 claim에만 `level_plan_*` 출처 키가 더해지고 매도 claim에는 없다.

## Upbit P1 실거래 실행 품질 파일럿 (hk 7372)

   hk 7372의 명시 운영자 결정(2026-11-29, `decision/2026-11-29/at-live-pilots-approved`)은 Upbit P1 실행 품질 파일럿만 허용한다. `UPBIT_EXECUTION_PILOT_ENABLED`가 정확히 `true`이고 호출별 `--confirm`이 있어야 한다. KRW-BTC·KRW-ETH, 주문당 200,000 KRW, KST 하루 40건·실현손실 100,000 KRW, 총 노출 2,000,000 KRW, 종료일 2026-12-31 KST를 고정한다(운영자 결정 `decision/2026-12-03/at-live-pilot-caps-stage1`, 이전 50,000/40건/50,000/1,000,000 KRW에서 상향). 기존 실주문 가드에 계좌 지문, 킬 스위치, 추가 전용 선점 기록을 더한다. 송신 결과가 불명확하면 예약을 유지하고 재송신하지 않는다. 손실매도는 운영자 카드 경로로 남긴다.
   hk 8442: 선택 `run-once --level-plan-id <id>`는 `upbit` 라이브 레벨 플랜에서 진입 마켓(KRW-BTC·KRW-ETH만)을 고르고 매수 claim에 플랜 출처를 남기며, 최우선 매도호가가 플랜 매수 지정가 이하이면서 플랜 무효화가보다 위이고, 최우선 매수호가가 플랜 손절가보다 엄격히 위일 때만 새 진입을 보낸다. 활성·매수·라이브·미만료·고정 마켓이 아니면 새 진입만 쓰기 없이 거부하고(미해결 주문 복구·열린 매수 청산은 그대로 진행), 가격 방식·상한·게이트는 바꾸지 않는다.

운영자 결정 `decision/2026-11-29/at-live-pilots-approved`에 따라 hk 6024의
호가 리플레이 추정치를 실제 주문·체결 증거로 비교한다. KRW-BTC와 KRW-ETH를
각각 세 라운드씩 번갈아 선택한다. 각 시장에서 `taker_now`(반대편 최우선호가의
지정가), `join_touch`(자기 쪽 최우선호가), `inside_tick`(자기 쪽에서 스프레드
안으로 한 틱)을 이 순서로 적용한다. 스프레드 안에 틱이 없으면 해당 진입
라운드를 건너뛴 기록을 남긴다. 기존 매수 가드가 지정가를 최근 체결가보다
높다고 거부하면 해당 라운드의 호가·거부 기준가를 기록하고 다음 라운드로
넘어간다. 마지막 매수 체결 15분 후 같은 방식으로 체결량을
매도한다. 대기 주문은 60초 후 취소하고 잔량을 자동 전환하지 않는다. 청산
잔량과 평균매수가 × 1.01 미만의 청산은 운영자 카드로 인계한다.

- CLI는 `python -m scripts.upbit_execution_pilot`이다. 운영자는 같은 AT PostgreSQL을 사용하는 환경에서 `enroll --confirm`을 한 번 실행한다. 이후 `run-once`는
  기본 dry-run이며 네트워크와 저널에 접근하지 않는다. 예외로 `--level-plan-id`를 준 dry-run은
  설정된 PostgreSQL에서 플랜 SELECT 하나만 읽는다(두 경우 모두 브로커·저널 접근 없음). 실주문·취소는
  `UPBIT_EXECUTION_PILOT_ENABLED=true`와 호출별 `--confirm`이 함께 필요하다.
  주문당 200,000 KRW, KST 하루 40건·실현손실 100,000 KRW, 총 노출
  2,000,000 KRW, 종료일 2026-12-31 KST는 코드 상수다(운영자 결정
  `decision/2026-12-03/at-live-pilot-caps-stage1`로 stage 1 상향). 한 라운드씩 진행한다.
- hk 8442 레벨 플랜 진입: `run-once --level-plan-id <id>`는 `pilot_safety.level_plan_pick`
  으로 `upbit` 라이브 배치의 최신 플랜을 읽어(SELECT 하나) 새 매수의 마켓을 정한다.
  마켓은 KRW-BTC·KRW-ETH만, 활성·매수·라이브(`mock_only=false`)·미만료여야 하며 아니면
  새 진입만 막고 `level_plan_refused`와 닫힌 사유를 돌려준다(플랜을 읽지 못하거나 읽기가 10초 안에 끝나지 않으면 `plan_unreadable`). 첫 만료 판정은 읽기가 끝난 시각 기준이다. 플랜 만료는 진입 판단 때, claim 전 거부 결정을 저널에 쓰기 직전, claim 직전 마지막 fence 뒤, 송신 직전 훅의 fence 뒤, 송신 진입 기록 커밋 직후에 다시 확인한다. claim 전이면 쓰지 않고, 송신 진입 기록 전이면 `not_sent`/`plan_expired`로, 송신 진입 기록 직후면 훅이 반환하기 전에 거부해 전송이 시작되지 않으므로 `not_sent_after_marker`/`plan_expired`(수량 0)로 종결한다. 이 종결 기록을 기한(20초) 안에 증명하지 못하면 다시 쓰지 않고 `abort_terminal_unproven`을 돌려주며, 레그는 예약 상태로 남아 재송신되지 않는다. 저널은 이 종결을 claim과 송신 진입 기록만 있는 레그에서만 받는다. 거부 자체는 아무것도 쓰지
  않으며, 미해결 claim 복구와 열린 매수의 청산·인계는 플랜과 무관하게 그대로 진행한다. 새 진입은 최우선
  매도호가가 플랜 `buy_limit_price` 이하일 때만 보낸다(플랜 자체의 `ask_at_or_below`
  트리거; 모든 가격 방식이 매도호가 이하라 주문가도 플랜 지정가 이하). 조건이 맞지 않으면
  아무것도 쓰지 않고 `above_plan_buy_limit` 또는 `plan_buy_limit_unknown`을 돌려준다.
  레벨 플랜 모의 실행기(hk 8211)와 같이 매도호가가 플랜 `invalidation_price` 이하면
  `plan_invalidated`, 매수호가가 `stop_price` 이하면 `plan_bid_at_or_below_stop`, 둘 중
  하나가 없으면 `plan_levels_unknown`으로 쓰기 없이 진입하지 않는다.
  매수 claim에 플랜 id·버전·배치·채점 실행·매수 지정가를 남긴다. 열린 매수의 청산,
  가격 방식, 상한, 게이트, 저널, 재송신 금지, 손실매도 가드는 바뀌지 않는다. dry-run은
  플랜만 읽어 고른 마켓과 지정가를 보여 준다.
- `public.upbit_execution_pilot_events`는 호스트와 컨테이너 수명에 독립적인
  AT PostgreSQL 저널이다. 서비스 한 곳이 쓴다. 등록·실행은 DB advisory lock으로
  직렬화하며 송신·취소 진입 이벤트는 요청 전에 별도 트랜잭션으로 커밋한다.
  마이그레이션은 UPDATE·DELETE·TRUNCATE를 막고 `at_app`에 SELECT·INSERT를
  조건부로 부여한다. 회고 소비자는 `id` 순으로 `occurred_at`과 `event` JSON을
  읽을 수 있다. `status`는 사건·체결·수수료·실현손익을 읽는다. `kill`은 신규
  송신을 막는 영구 이벤트를 추가한다. kill·기한 이후에도 이중 게이트와 같은
  계좌 검증을 거쳐 해당 저널의 대기 주문을 정리할 수 있다.
- 주문은 기존 실주문 계층의 동일 조건 preview와 approval hash 및 송신 직전
  훅을 사용한다. 계좌 지문을 각 선점과 결속하고 송신 직전에 확인한다. 선점 키가
  Upbit identifier다. 선점·송신 진입이 커밋된 뒤 응답이 없으면 identifier와
  UUID의 조회로만 복구한다. 조회 실패나 불완전한 체결 목록은 예약을 유지한다.
  취소도 불명확하면 조회만 한다. 원래 DELETE가 HTTP 429로 거부된 증거가
  해당 시도에 커밋됐고 제한 창 이후 같은 UUID를 다시 조회해 대기 중임을
  확인한 경우에만 새 취소 시도를 연다.
- 증거는 주문 UUID, identifier, 지정가·수량·시장·방향과 체결 UUID 및 합계를
  대조한다. 매도는 파일럿 매수 체결분으로 제한하고 주문 가능 잔고가 그 수량
  이상이어야 한다. 신규 매수 시 두 파일럿 시장의 기존 보유를 거부한다. 송신
  시장에 대기 주문이 있거나 계좌 증거를 읽지 못하면 거부한다. 기존 손실매도
  가드, 쿨다운과 실주문 레저를 유지한다. 기준 호가 단위는
  [Upbit KRW 호가 정책](https://docs.upbit.com/kr/docs/krw-market-info)을 따른다.
- `deploy/dagu/at-upbit-execution-pilot/`의 수동 사본에는 스케줄이 없다.
  실주문 사용 시 AT PostgreSQL과 기존 수동 CLI 게이트를 사용한다.

운영자 청산 인계가 기록되면 `status`에서 신호 ID와 잔여 수량을 확인한다.
기존 수동 승인 카드의 thesis를 `upbit_p1_handoff:<signal_id>`로 지정하고,
같은 계좌의 잔여 수량에 한해 카드로 청산한다. 체결 후
`settle-handoff --signal <signal_id> --proposal <proposal_uuid>`로 승인 카드의
주문 UUID·체결·수수료를 대조한다. 증거가 전체 잔여 수량을 입증하면 실현손익과
함께 저널에 추가한다. 이 명령은 브로커 조회만 수행한다. 신규 매수는 하루
청산 슬롯 하나를 남기고, 마지막 날에는 두 대기 시간과 보유 시간을 확보한다.

5,000 KRW 미만 또는 주문당 200,000 KRW 상한을 넘는 청산은 사유와 잔량을
저널에 한 번 기록하고 운영자 인계로 전환한다. 거래소 최소 금액 미만 잔량도
귀속과 노출에 남는다. 실현손익은 매도 체결의 KST 날짜에 귀속한다. 같은 주문의
수수료는 체결 대금 비율로 배분하며, 여러 날에 걸쳐 수수료 귀속이 불명확하면
일일 손실 한도에 보수적으로 반영한다.


## Bithumb 연구 관측 (hk 7391)

- `app/services/brokers/bithumb/` REST 표면은 고정 `GET` 경로만 사용한다. 공개 호가·최근 체결·1분봉·두 종류의 경보와, 인증이 필요한 계좌·입출금 현황·`orders/chance`를 조회한다. JWT HS256 키는 설정의 `BITHUMB_API_KEY`와 `BITHUMB_API_SECRET`에 둔다.
- 전송 경계는 `https://api.bithumb.com`과 `wss://ws-api.bithumb.com/websocket/v2/private`다. HTTP와 WebSocket 모두 리다이렉트와 환경 프록시를 비활성화한다. WebSocket 송신은 `myOrder`·`myAsset` 구독 페이로드로 한정한다.
- `scripts.collect_bithumb public|private|stream`은 기본 dry-run으로 관측 건수만 출력한다. `--commit`은 서비스 writer를 통해 `research.bithumb_market_observations` 또는 `research.bithumb_private_observations`에 append한다. 양쪽 테이블은 UPDATE·DELETE·TRUNCATE를 거부한다. `stream`은 기본 60초이며, `--raw-jsonl`은 `stream --commit`에서만 사용한다. 파일은 Git 작업 트리 밖에 두며 소유자 전용 권한을 요구한다.
- 공개 시장은 `KRW-BTC`, `KRW-ETH`, `KRW-XRP`다. 호가는 시장별 단일 요청으로 제공자 최대 30단계를 받으며, 체결은 시장당 최근 100건, 1분봉은 최근 60개를 읽는다. 1분봉에는 진행 중인 봉의 스냅샷도 포함될 수 있다. UTC `first_received_at`은 응답 또는 프레임 수신 시점이고 `provider_time`은 제공자 시각이 있는 경우만 채운다. 경보 종료 시각은 원문 KST 값으로 보관한다. 경보 목록의 빈 배열도 관측이며, `wallet_state`와 거래 상태는 각 원본 응답에 별도로 유지한다. 미확인 wallet 상태도 원문을 유지한다.
- JSON 응답의 소수는 float를 거치지 않고 정확한 10진 문자열로 기록한다. 제공자 순번이 있는 공개 체결은 시장·체결 시각·순번 기준으로 중복 삽입을 막고 첫 커밋의 수신 시각을 유지하며, 순번 없는 체결과 다른 종류의 반복 관측은 별도 행으로 보관한다. 주문·잔고 이벤트는 연구 관측이며 주문 원장이나 체결 부킹으로 연결되지 않는다.
- Dagu 사본은 `deploy/dagu/at-bithumb-readonly/`에 있으며 등록과 스케줄은 없다.
### Unattended pilot safety (hk 7441)

The operator decision `decision/2026-11-30/at-unattended-pilots` and scope
reply [r86642209ts] set a shared 1,000,000 KRW threshold on realized net
P&L across P2, P4, P5, P6, and P7 since each pilot began. Foreign-currency
amounts are converted through the existing FX service. Unreadable journal
or required FX evidence trips the shared kill. Each pilot retains its
existing position and order limits for open exposure and its daily loss gate.

Evidence reads, cancellations, and eligible exits can continue during a global kill.

운영자 범위 확인(hk 8926)에 따라 모든 pilot이 사용하는 같은 공유 검사에 P7의 증명된 누적 순실현손익과
저널 watermark를 포함한다. P7 주문이 열려 있거나 미해결이거나 기록된 BNB 수수료의 USDT 가치를
입증하지 못하면 P7 손익은 미상이며 기존 공유 kill 규칙을 따른다. BNB 수수료 수량은 원문 그대로 기록한다.
dispatch 뒤 outcome·증거가 기록되기 전의 미상도 포함하므로 다른 pilot이 이를 검사하면 공유 kill이 래치될 수 있다.

The operator resumes with `python -m scripts.pilot_global_kill resume
--confirm --actor operator:<name> --reason <reason>`. System and design
actors cannot use the CLI resume path. PostgreSQL role separation for resume
is tracked under hk 7479.

The P4 cost projection covers the dedicated pilot account from 2026-11-30
UTC using bounded daily commission and funding reads. Missing or truncated
coverage means unknown. The shared kill and resume writers take the same
transaction lock that pilot journals take for their final entry claim check.

Under `decision/2026-11-30/at-unattended-pilots`, a P4 fill whose signed
income is pending blocks new entries for up to 30 minutes from broker fill
evidence without latching the global kill. Incomplete coverage at expiry
is unknown and latches the shared kill. Independent unknown inputs still
latch immediately. Terminal fills are recorded before income refresh.

P4 account resolution for the shared kill (hk 7651): P2 and P6 runners do
not carry `BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT`. A fingerprint passed
in, or present in the environment, is used and must match rows in the P4
journal; a configured fingerprint absent from a non-empty journal is unknown
(`p4_account_mismatch`), and a set value that is not 64 lowercase hex is
unknown (`p4_account_fingerprint_invalid`) without reading the journal. Only
when it is unset or empty do the P4 journal's distinct fingerprints
decide: exactly one is used, two or more are unknown (`p4_account_ambiguous`).
An empty P4 journal is zero realized either way. Unknown still latches the
shared kill; thresholds and exits are unchanged.

## Binance 실계좌 체결 수집 (hk 8924)

운영자 결정 `decision/2026-12-14/at-binance-live-fill-reads`에 따라
`python -m scripts.collect_binance_live_fills`가 계좌 지문을 확인하고 체결 증거를 수집한다.
`BINANCE_LIVE_FILLS_ENABLED`가 정확히 `true`여야 한다. 기본 실행은 DB 세션을 열지 않고
종목별 건수를 출력한다. `--commit`은 완전한 종목별 결과를 단일 writer로 저장한다.
`--product` 기본값은 `all`, `--since` 기본값은 실행 24시간 전이다. 시각에는 UTC 오프셋을 명시한다.
반환 코드는 성공 0, 읽기 또는 저장이 실패한 종목이나 탐색 단계가 있으면 1, 실행 거부는 2다.
Dagu 사본은 15분 간격이며 미등록이다.

서명 GET은 현물 계좌와 체결, USD-M 잔액·포지션·손익 내역·체결 경로를 사용한다.
현물은 현재 잔액의 기초 자산을 USDT 및 보유 중인 지원 호가 자산과 조합한다.
USDT 잔액은 보유 중인 EUR·MXN·TRY 마켓의 기초 자산으로도 사용한다.
자동 후보에서 Binance가 잘못된 심볼 코드(-1121)를 반환하면 건너뛰고, 명시 종목의 같은 응답은 실패로 보고한다.
잔액이나 이 조합으로 발견할 수 없는 종목은 `--symbols`로 지정한다.
USD-M은 명시 종목, 포지션과 손익 내역의 종목, P4 네 종목을 사용한다.
현물과 최근 USD-M 체결은 시간 범위로 첫 페이지를 읽고 필요하면 `fromId`로 이어 읽는다.
이때 페이지 한도는 각 시간 범위에 적용한다.
과거 USD-M 체결과 손익 내역은 날짜 범위로 조회하며, 가득 찬 응답은 범위를 나눠 다시 읽는다.
USD-M 체결의 조회 범위는 Binance가 제공하는 최근 3개월이다. 페이지 한도 또는 1ms 범위의 포화로
완전한 조회를 증명할 수 없으면 해당 결과를 실패 처리한다.

`review.binance_live_fills`는 계좌 지문·상품·종목·체결 ID로 중복을 제거하고 첫 관측을 보존한다.
거래소 숫자 문자열은 정확한 decimal로 저장한다. USD-M 체결의 주문 ID는 같은 계좌·종목의
P4 종결 증거를 통해 claim key로 연결한다. 저널을 읽지 못했거나 미해결 claim이 있을 때
P4 주문 ID로 확인되지 않은 체결이 있는 종목은 저장 전에 실패 처리한다. 문제가 해소되면 해당 체결 시각을
포함하는 `--since`로 재수집할 수 있다.
`live_fills.reader.list_fills`는 상품·종목·거래소 체결 시각 하한·출처로 조회한다.

### Fillwire HTTP 체결 수집 (hk 8940)

`POST /trading/api/binance-live-fills/ingest`는
`BINANCE_LIVE_FILLS_INGEST_ENABLED`가 정확히 `true`일 때만 열린다(그 외 DB 접근 전 404).
`X-Binance-Fills-Ingest-Token`을 `BINANCE_LIVE_FILLS_INGEST_TOKEN`으로 검증한다.
토큰 미설정은 403, 누락·불일치는 401이며 세션 쿠키는 토큰을 대체할 수 없다.

요청의 `source_run_id`는 전송 식별자이며 `fills`는 1~200개다. 가격·수량·수수료·손익은
정확한 decimal 문자열이고 `trade_time`과 `received_at`은 RFC3339다.
종목은 Binance의 대문자 표기를 사용하고 체결가와 체결 수량은 0보다 커야 한다.
현물과 USD-M 모두 `BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT`와 일치해야 한다.
REST 수집기와 같은 귀속 함수 및 INSERT를 사용한다. 항목별 savepoint로 처리하며 응답의
`results`는 요청 순서대로 `status`(`inserted`, `unchanged`, `rejected`)와
`reason`(문자열 또는 null)을 담는다. 자연키가 이미 저장됐으면 `unchanged`다.
미해결 P4 claim으로 귀속을 판단할 수 없으면 `attribution_pending`으로 거부하며 저장하지 않는다.
이후 재전송 또는 REST 대사에서 다시 판단한다.

### Binance 실계좌 조회 MCP (hk 9342)

`binance_live_get_account`는 `BINANCE_LIVE_ACCOUNT_READ_ENABLED`가 정확히 `true`일 때 DEFAULT에만 등록하는 읽기 전용 도구다. crypto 레인의 근거는 `spec:binance-live-account-read`다.

- 동일한 `BINANCE_LIVE_API_KEY`와 `BINANCE_LIVE_API_SECRET`으로 USD-M balance의 USDT 계좌 별칭 해시를 `BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT`와 먼저 대조한다. 설정 오류에는 키 이름만 반환한다. 증명이 불가하거나 지문이 다르면 제품 데이터 없이 전체 조회를 거부한다. Spot 전용 대체 경로와 별도의 Spot 지문 설정은 없다.
- 계좌 증명 후 Spot 잔고·일반 미체결 주문, USD-M 포지션·일반 미체결 주문·조건 주문은 독립 결과다. 성공 시 `status=ok`와 `data`, 실패 시 `status=error`와 고정 `reason`을 반환한다. 성공한 빈 목록은 확인된 결과다. `fetched_at`은 UTC 조회 완료 시각이며 원천 시각은 `time`·`updateTime`으로 보존한다. 금액과 수량은 정확한 decimal 문자열이다. USD-M 레버리지와 마진 유형은 기존 P4에서 사용하는 GET `symbolConfig`로 보강한다. Spot의 `reduceOnly`, Spot 주문 응답에 없는 `stopPrice`, 조건 주문 응답에 없는 `executedQty`는 null이다.
- P4 저널의 같은 심볼·방향에서 증명된 진입 체결에서 연결된 청산 체결을 차감한다. 남은 단일 진입 수량과 포지션 수량이 일치하면 `owner=p4`, 미청산 후보가 없으면 `manual`, 미결 증거·수량 불일치·저널 조회 불가면 `unknown`이다.
- 전송은 기존 Binance 체결 수집기의 서명 GET 클라이언트를 공유한다. MCP 도구가 사용하는 경로는 Spot `account`·`openOrders`, USD-M `balance`·`positionRisk`·`symbolConfig`·`openOrders`·`openAlgoOrders`다. 브로커 또는 저널 쓰기 경로가 없다.

### Binance spot manual pilot P7 core (hk 8926)

설계 세션이 `consult-8926-root3` §3.1의 범위 축소를 승인했다(hk 8926 댓글 50870).
이 단계는 추가 전용 저널, 증거 검증·투영, DB 전용 kill, 읽기 전용 대사, readiness와
P7을 포함한 공유 손실 리더·watermark만 제공한다. P7 주문 API·인증 미들웨어·실제 주문/취소
송신·IOC 라인 경로는 없다. 실주문 전체 수명주기는 운영자 답변을 선행하는 hk 8927,
fillwire 라인·IOC는 hk 8929에서 다룬다. 이 코어를 API 또는 실주문 완성으로 기록하지 않는다.

- **읽기 전용 경계**: P7 클라이언트는 `https://api.binance.com`의 `GET /api/v3/order`,
  `/api/v3/openOrders`, `/api/v3/account`, `/api/v3/myTrades`, `/api/v3/exchangeInfo`,
  `/sapi/v1/account/apiRestrictions`만 허용한다. 서명 POST·DELETE, 선물·이체·출금 경로는
  transport 전에도 거부한다. readiness는 `enableSpotAndMarginTrading=true`를 요구하고
  `enableFutures`와 `permitsUniversalTransfer`는 불리언이면 true도 허용한다. 반면
  `enableWithdrawals`, `enableMargin`, `enablePortfolioMarginTrading`, `enableInternalTransfer`는
  모두 false여야 하며 일곱 필드 중 하나라도 없으면 거부한다. 계좌 지문 불일치도 거부한다.
- **저널과 대사**: `review.binance_spot_pilot_events`는 claim·dispatch·outcome, 주문 관측과
  체결, kill을 추가 전용으로 저장한다. UPDATE·DELETE·TRUNCATE와 비어 있지 않은 저널의
  downgrade는 거부한다. 대사는 P7 claim에 결속된 주문 GET과 완전한 `myTrades`만 사용하며,
  주문 식별자·조건·수량·금액 합계와 종전 체결 ID·불변 내용을 검증한다. 각 체결의 `quoteQty`는
  입증된 `price × qty`와 정확히 같아야 한다. 거래소의 해당 과거 체결에 적용된 반올림 규칙을
  입증하지 못했으므로 실제 반올림 체결도 보수적으로 보류될 수 있다. 수수료 수량 원문은 저장한다.
  이전에 저장된 `0E-8` 등 유한하고 제한된 decimal은 저널에서 읽되 거래소 wire 파서는 엄격히 유지한다.
- **kill과 공유 검사**: `kill`은 거래 gate나 브로커 연결 없이 DB에 기록한다. dispatch 뒤 outcome이
  없거나, `uncertain`/`accepted` 주문이 증명된 terminal GET까지 도달하지 않으면 `kill_pending`이다.
  새 claim과 kill은 같은 P7 트랜잭션 잠금으로 순서를 정한다. kill이 먼저 기록되면 claim은 거부된다.
  outcome 자체가 없을 때는 terminal GET만으로 발신자 종료를 추정하지 않는다. 직접 거절과
  `client_pre_wire`는 검증된 증거가 있을 때만 종결한다. BUY dispatch의 저널 전용 검사는 승인된 공유
  watermark에 자신의 dispatch 한 건을 더해 저장하고, 이후 lease·local/global kill과 watermark를
  짧은 잠금 아래 재검사한다. 이 코어는 실제 HTTP 전송을 하지 않는다. 다른 pilot의 증거 변경 또는
  미상 watermark는 닫힌다. P2·P4·P5·P6·P7 누적 순실현손익과 기존 1,000,000 KRW 공유 kill을
  사용하며 열린 P7 주문이나 BNB 수수료 가치 미상은 기존 미상 래치를 따른다. FX와 공개 P4 funding,
  P4 저널 income 증거는 P7 키 없이 기존 경로로 읽는다.
- **수동 도구**: `python -m scripts.binance_spot_live_pilot {readiness,status,kill,reconcile}`.
  reconcile은 기존 주문 GET만 수행하며 기존 기본 off gate와 request_id별 확인을 유지한다.
  kill은 gate 없이 독립 DB 연결로 동작한다. API 키·secret·계좌 지문 설정은 기존 P7 이름을 사용한다.
  스케줄러 연결은 없다.
- **향후 실주문 계약**: BNBUSDT는 고정 목록에 남되 수수료 상한이 증명되기 전 신규 매수와 매도를
  `bnb_fee_bound_unproven`으로 막는다. 이 코어는 양쪽 신규 claim을 같은 사유로 DB 접근 전에 거부하고
  status의 고정 목록에 비활성 사유를 표시한다. 나머지 다섯 종목과 200 USDT·KST 하루 20건·600 USDT·
  일 실현손실 50 USDT·신규 매수 종료일 상수는 변경하지 않는다. hk 8927은 공용 계좌의 소유 수량과
  외부 차감 경쟁, 제3자산 수수료 가치, 송신·취소·복구의 완전한 수명주기를 해결해야 한다.
  hk 8929가 IOC를 도입할 때 line_ref·line_price·rationale과 SELL-only를 보존하고,
  `max(bid×0.998, line_price×0.99)` 하한을 tick에 올림한다. 송신 직전 새 bid의 하한을 충족하면
  기존 가격을 유지하고 아니면 한 번 재가격한다. bookTicker의 5초는 로컬 요청 시작 시각부터 잰다.
- **배포 순서와 롤백 증거**: 이 코어는 실 P7 체결을 생성할 경로가 없으며 정적 검사와 가짜 transport로
  그 범위를 검증한다. 이는 현재 운영 이미지가 P7-aware라는 배포 증거가 아니다. hk 8927에서 실전 송신을
  허용하기 전에 schema와 P7-aware 공유 리더를 먼저 배포하고, 모든 동시 BUY 실행 이미지와 허용 롤백
  이미지가 P7 손익·watermark를 읽는다는 실제 환경 증거를 기록해야 한다. P7 증거가 있는 DB에서
  구 리더로 되돌리기 전에는 기존 공유 kill로 모든 신규 진입을 차단하고, P7-aware 호환 리더 없이
  resume할 수 없음을 운영 절차로 입증해야 한다. 이 PR은 배포나 구 이미지의 안전성을 주장하지 않는다.

## 실시간 보유 읽기 API (hk 9531)

- `GET /trading/api/holdings?market=kr|us|crypto|crypto_futures`의 기본 시장은 `kr`이다.
  `AuthMiddleware`는 DB·브로커 접근 전에 `HOLDINGS_READ_ENABLED=true`를
  요구한다(기본 false, 비활성 또는 GET 외 메서드 404). 기존
  `RETRO_API_READ_TOKEN`을 재사용하며, 설정이 없으면 403, `X-Retro-Read-Token`이
  없거나 일치하지 않으면 401이다. 세션 쿠키로 토큰을 대체할 수 없다.
- `KISHomeReader`는 통합증거금의 USD 값이 0이거나 결측이면 해외증거금을 조회한다. 같은 미국 USD 행에서 예수금과 일반주문가능금액이 모두 확인되고 기존 안전 검사를 통과한 경우에만 두 값을 사용한다. 확인한 0은 경고 없이 유지하고, 조회 실패·행 누락·금액 미확인 시에는 두 값을 모두 `null`로 두고 USD 보조 경고 한 건을 남긴다.
- HTTP 보유 캐시 v2는 Redis의 `holdings:v2:<account_mode>:<market>:<scope>` 해시에
  포지션, `read_at`, `verified_at`, 변경 신호(`dirty`)를 저장한다. 지원 키는
  `kis_live:kr`, `kis_live:us`, `toss_live:kr`, `toss_live:us`,
  `upbit:crypto`, `binance_spot:crypto`, `binance_usdm:crypto_futures`,
  `manual:kr`, `manual:us`다. `scope`는 계좌 및 실행
  환경을 구분하는 지문이다. 요청 시장의 키만 읽고 갱신은 키별
  single-flight로 해당 소스만 조회한다. 토스 갱신은 내부 보유 캐시를 건너뛰고
  브로커 응답에서 요청 시장의 포지션을 사용한다. 암호화폐 수기 보유와 Redis
  연결 장애 시의 GET은 해당 시장의 원천을 직접 읽고 같은 프로세스의 동시
  조회를 합친다.
- Binance는 기존 실계좌 읽기 설정과 계좌 지문 검증을 재사용한다. 지문 검증 뒤
  Spot은 현물 잔고만, USD-M은 선물 포지션만 읽는다. 설정이 없거나 읽기 게이트가
  꺼진 경우 해당 계좌만 `status=error`, `error_class=configuration_unavailable`을 반환한다.
  Spot은 USDT와 잔고 0인 자산을 제외하고 자산명을 `symbol`과 `currency`에,
  가용·잠금 잔고의 합을 `quantity`에 넣는다. 평균 단가, 현재가, 평가액은 null이다.
  USD-M은 수량 0인 포지션을 제외하고 거래소 심볼, `side`(`long` 또는 `short`),
  부호 있는 `quantity`, 진입가(`average_cost`), 미실현 손익(`profit_loss`),
  제공되는 경우 마크 가격(`current_price`), `currency=USDT`를 반환한다.
- 변경 신호가 없고 `read_at`이 10분 이내인 키는 저장된 값을 제공한다.
  변경 신호가 있거나 더 오래된 값은 즉시 반환하면서 백그라운드 갱신을 시작한다.
  저장된 값이 없으면 최대 25초 기다린다. 이때 갱신 후 변경 신호를 확인하지 못하면
  갱신 결과를 `stale=true`로 반환한다. `cache_age_seconds`는 반환에 사용된
  캐시 값 중 가장 오래된 값의 나이이며, 값이 없으면 null이다.
- 응답은 `market`, UTC `read_at`, `cache_age_seconds`, `accounts`를 제공한다.
  각 계좌는 `account`(계좌 모드), `status`(`ok` 또는 `error`), `error_class`,
  `positions`와 계좌별 UTC `read_at`, `verified_at`, `refreshing`, `stale`을
  제공한다. 포지션 필드는 `symbol`, `name`, `quantity`,
  `average_cost`, `current_price`, `evaluation_amount`, `profit_loss`,
  `profit_rate`, `currency`, `price_as_of`다. 포지션 수치는 10진 문자열로
  제공하며 값이 없으면 null이다. 응답에 계좌번호, 인증정보, 원본 오류를 담지 않는다.
- 이 API는 읽기 전용이다. DB, 주문, 제안, 승인, 원장 쓰기를 수행하지 않는다.
  HTTP 응답은 보유 금액 하한 없이 소액·미가격 포지션을 포함하며 전략 신호와
  매도가능 수량 보강을 요청하지 않는다. 요청 시장의 보유 조회 오류는 계좌에 표시하고,
  시세 오류는 해당 포지션의 계좌에 표시한다. 시세 조회 중 Upbit 심볼 목록을
  읽지 못해도 보유 수량을 반환하고 시세 갱신이 필요한 계좌에 `price_unavailable`을
  표시한다. MCP 호출의 기존 보유 조회 동작은 그대로 적용된다.
- `POST /trading/api/holdings/refresh`는 `HOLDINGS_REFRESH_ENABLED=true`에서
  활성화된다(기본 false, 비활성 404). 기존 execution-ledger ingest 토큰과
  헤더 설정을 재사용한다(미설정 403, 불일치 401). 본문은
  `{account_mode, market, reason, event_ref?}`다. `fill`과 `order_event`는
  키에 변경 신호를 표시하고 갱신한다. `periodic`은 해당 키를 다시 읽어
  보유 심볼·수량·포지션 방향·평균 단가·통화가 같으면 `verified_at`과 시세 정보를
  갱신하고, 보유 내역이 다르면 값을 교체한다. 이전 값과 보유 내역이 다르고
  조회 시작 시점과 조회 도중에 변경 신호가 없으면 갱신 결과를 저장한 쪽이
  계좌 모드, 시장, 변경 심볼을 `holdings_unsignalled_change` 카운트 로그에 한 번 남긴다.
  GET 백그라운드 갱신과 `periodic`이 결과를 공유하면 기다린 쪽은 기록하지 않는다. 이 지표 로그는
  Sentry로 전송하지 않는다. 응답은 `{status, read_at}`이며 상태는
  `unchanged`, `replaced`, `refreshed`, `error`다.
- execution-ledger HTTP ingest가 KIS 실계좌 웹소켓 체결을 신규 반영하거나
  갱신하면 원장 커밋 뒤 해당 KIS 시장 키에 변경 신호를 기록한다. 기록 실패는
  커밋과 ingest 응답에 영향을 주지 않는다. 이 캐시는 매도가능 수량을 저장하지
  않으며 주문 직전 브로커 조회는 ROB-1310 규칙을 따른다.
