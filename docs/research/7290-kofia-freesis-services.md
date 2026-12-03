# 7290 — 금융투자협회 FreeSIS 통계 서비스 조사

대상: 금융투자협회 종합통계 포털 `https://freesis.kofia.or.kr` (공개 페이지, 로그인 없음)
작업: hk 7290 — 신용거래융자 잔고, 투자자예탁금, 공매도 통계, 대차거래 시계열을 평문 HTTP 요청으로 수집할 수 있는지 조사
조사 시각: 2026-12-03 KST (UTC 02:00–02:06)
결론: **평문 요청으로 데이터가 돌아온 시계열이 없다. 수집기는 만들지 않았다.** 아래 「정지 규칙 적용」 참고.

## 1. 결론 요약

| 시계열 | 평문 요청으로 데이터가 옴 | 수집기 |
|---|---|---|
| 신용거래융자 잔고 | 아니오(확인 불가) | 없음 |
| 투자자예탁금 | 아니오(확인 불가) | 없음 |
| 공매도 통계 | 아니오(확인 불가) | 없음 |
| 대차거래 | 아니오(확인 불가) | 없음 |

- 데이터 페이지 `/stat/main.do` 는 평문 GET 에 빈 본문을 주며, `X-BotManager-Location` 헤더로 봇 탐지 차단 페이지(`detectionType=72`)로 보낸다. 세 번 재시도해도 같았다.
- 데이터 서비스를 부르는 `callProframe.js` 는 평문 경로로 찾을 수 없었다(추측한 세 경로 모두 오류 페이지로 리다이렉트). 그래서 서비스 이름·파라미터·응답 필드를 확인하지 못했다.
- 2026-11-29 첫 시도 때 본 「에러가 발생하였습니다」 점검 페이지(`/common/error.html`)는 오늘도 서버가 리다이렉트 목적지로 쓴다.
- 우회 시도는 하지 않았다: 브라우저 자동화, 봇 탐지 스크립트 실행, `BM-session-id` 쿠키 재사용, User-Agent 변경, 봇 탐지 도전 응답 해결은 모두 범위 밖이다.

## 2. 정지 규칙 적용

brief 의 정지 규칙: 「FreeSIS 가 다시 점검 페이지를 주거나, 시계열이 브라우저·봇 탐지 쿠키에만 응답하면 우회하지 않는다. 평문 요청에 응답하는 시계열에 대해서만 수집기를 만든다. 하나도 없으면 PR 은 이 조사 문서만 둔다.」

- 점검 페이지: 있음(`/common/error.html` 로 리다이렉트되는 경로가 여러 개).
- 봇 탐지 전용: 데이터 진입 페이지 `/stat/main.do` 가 봇 탐지 차단을 준다.
- 따라서 수집기 0개, 마이그레이션 0개, DAG 사본 0개. 이 PR 은 조사 문서 하나다.

## 3. 조사 기록 (평문 요청)

요청 조건: `curl` 기본 설정, 리다이렉트 자동 추적 없음, 요청 사이 2초 이상, 쿠키·로그인 없음. 응답 헤더와 본문 첫 바이트 모양만 기록한다.

| 경로 | HTTP 상태 | 콘텐츠 타입 · 크기 | 본문 모양 · 비고 |
|---|---|---|---|
| `/robots.txt` | 307 → `/common/error.html` | text/html · 166 B | 로봇 규칙 파일이 서비스되지 않는다. 규칙을 확인할 수 없다. 보수적으로 아래 요청 간격을 유지했다. |
| `/` | 200 | text/html · 990 B | 프레임셋. `<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Frameset//EN"` 로 시작. `window['BotManager-config']` 를 설정하고 `/bm-collect/agent.js` 를 로드한다. 프레임 `src="/index.jsp"`. |
| `/index.jsp` | 302 → `/stat/main.do` | text/html · 864 B | 이동 안내 페이지. |
| `/stat/main.do` (3회 재시도 + 1회 헤더 확인) | 200 | application/json · **0 B** (Content-Length 0) | 본문이 비어 있다. 응답 헤더 `X-BotManager-Location: https://freesis.kofia.or.kr/botmanager/deny/1/index.html?…detectionType=72…` 와 `Set-Cookie: BM-session-id=…` 가 붙는다. 봇 탐지 차단이다. |
| `/common/error.html` | 200 | text/html · 898 B | 「에러가 발생하였습니다. 잠시 후 다시 이용해주세요.」 Last-Modified 2024-05-05. 점검·오류 공통 페이지다. |
| `/bm-collect/agent.js` | 200 | application/javascript · 194,200 B | 봇 탐지 에이전트(`X-BotManager-Browser-Agent: 1.7.0`). 내용은 분석하거나 실행하지 않았다. |
| `/stat/img/icon/favicon.ico` | 307 → `/common/error.html` | text/html · 166 B | 메인 페이지가 링크하는 정적 자산도 서비스되지 않는다. |
| `/stat/js/callProframe.js`, `/js/callProframe.js`, `/stat/common/js/callProframe.js` | 307 → `/common/error.html` | text/html · 166 B each | 추측한 경로다. 실제 파일 위치는 알 수 없다. |

관찰 요약:

- 정적 자산과 알 수 없는 경로가 모두 같은 점검 페이지로 리다이렉트된다. 이것만으로는 서비스 중단과 경로 없음을 구분할 수 없다.
- 데이터 진입 경로만 200 응답을 주면서 빈 본문과 봇 탐지 헤더를 준다. 이 패턴은 평문 요청에 대한 데이터 응답이 아니다.

## 4. 시계열별 상세 (확인 불가 항목 포함)

Acceptance 1 의 형식에 맞춘 표다. 「미확인」은 평문 요청으로 확인하지 못했다는 뜻이며, 값이 없다는 뜻이 아니다.

### 4.1 신용거래융자 잔고 (신용거래융자)

| 항목 | 값 |
|---|---|
| 서비스 이름(callProframe 호출 대상) | 미확인 |
| 파라미터 · 날짜 범위 제한 | 미확인 |
| 응답 필드 · 단위 | 미확인 |
| 가장 이른 제공 날짜 | 미확인 |
| 평문 요청 결과 | 아니오 — 데이터 진입 경로가 봇 탐지로 차단됨(`/stat/main.do`, detectionType=72) |

### 4.2 투자자예탁금

| 항목 | 값 |
|---|---|
| 서비스 이름 | 미확인 |
| 파라미터 · 날짜 범위 제한 | 미확인 |
| 응답 필드 · 단위 | 미확인 |
| 가장 이른 제공 날짜 | 미확인 |
| 평문 요청 결과 | 아니오 — 위와 같다 |

### 4.3 공매도 통계

| 항목 | 값 |
|---|---|
| 서비스 이름 | 미확인 |
| 파라미터 · 날짜 범위 제한 | 미확인 |
| 응답 필드 · 단위 | 미확인 |
| 가장 이른 제공 날짜 | 미확인 |
| 평문 요청 결과 | 아니오 — 위와 같다 |

### 4.4 대차거래

| 항목 | 값 |
|---|---|
| 서비스 이름 | 미확인 |
| 파라미터 · 날짜 범위 제한 | 미확인 |
| 응답 필드 · 단위 | 미확인 |
| 가장 이른 제공 날짜 | 미확인 |
| 평문 요청 결과 | 아니오 — 위와 같다 |

## 5. 이미 저장소에 있는 같은 개념의 데이터

FreeSIS 가 막힌 동안 같은 개념은 다른 소스로 이미 수집하고 있다. 이 조사는 그 표들을 바꾸지 않는다.

| 개념 | 기존 소스 · 표 | 근거 |
|---|---|---|
| 신용거래 · 공매도 · 대차거래 (종목별) | Toss OpenAPI · `kr_credit_trades_daily`, `kr_short_selling_daily`, `kr_securities_lending_daily` | hk 7288, `app/models/kr_short_credit.py` |
| 공매도 횡단면 (KRX 일별) | KRX 데이터 · `krx_short_daily` | hk 7302, `app/models/krx_short_daily.py` |
| 공매도 잔고 (운영자 추출) | KRX MDCSTAT30501 · `kr_krx_short_balance_daily` | hk 7347, `app/models/krx_short_balance.py` |
| 투자자예탁금 · 신용잔고 (시장 전체) | Naver 공개 JSON `trendDeposit` · `kr_market_deposit_credit` | hk 6786, `app/models/kr_market_daily.py` |

FreeSIS 의 값이 이들과 같은 정의인지는 이 조사로 확인하지 못했다. 정의 비교는 FreeSIS 값을 실제로 읽을 수 있게 된 뒤의 일이다.

## 6. 요청 간격과 robots 준수

- 모든 요청 사이 2초 이상을 두었다.
- `robots.txt` 가 서비스되지 않는다(307 → 점검 페이지). 규칙이 없으므로 준수할 규칙을 확인할 수 없다.
- `/stat/main.do` 는 총 5회 요청했다(첫 응답 확인 1회, 재시도 3회, 헤더 확인 1회). 그중 헤더로 봇 탐지 차단임을 확인한 뒤에는 이 경로를 더 요청하지 않았다.
## 7. 다음 단계 (이 PR 밖)

- 운영자가 브라우저로 같은 포털에 접속해 데이터 화면이 실제로 열리는지 확인하고, 그 화면이 호출하는 서비스 이름과 파라미터를 기록해 이 문서를 갱신할 수 있다. 그 작업은 봇 탐지를 우회하지 않는 범위에서만 한다.
- 평문 요청으로 응답하는 시계열이 나오면, 그 시계열마다 별도 PR에서 수집기를 만든다. 그 PR은 `scripts/collect_kr_short_credit_daily.py`(hk 7288)와 `scripts/collect_kr_market_daily.py`(hk 6786)의 패턴을 따른다.
- 이 PR은 스케줄러를 등록하지 않는다. 데이터를 점수나 전략에 쓰지 않는다.
