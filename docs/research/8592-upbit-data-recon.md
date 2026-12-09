# hk 8592 — Upbit 데이터 대조와 보조 입력 (연구, 읽기 전용)

작성: 2026-12-09 (KST). 코드: `research/upbit_data_recon/`. 집계: `research/upbit_data_recon/data/aggregates.json`.
쓰기·주문·스케줄러·유료 데이터 없음. 원자료(REST 응답, 녹화 집계, DB 덤프)는 git 밖에 있고 입력 해시만 집계 파일에 있다.

## 0. 결론

1. **가격 기준(Upbit 공개 REST)과 AT 저장소는 값이 같다.** AT `crypto_candles_1m`·`crypto_candles_1d`와 REST 1m·일봉은 겹치는 구간에서 OHLC·거래량이 한 건도 다르지 않다(4,5절 표). REST 15m도 REST 1m 집계와 같다.
2. **공백은 값 불일치가 아니라 수집 공백이다.** (a) AT 1m은 2026-11-25T14:57Z부터만 있다(그 전 11-16~11-25는 수집 안 함). (b) 2026-11-27T00:52Z → 11-28T08:08Z 약 31시간은 pi 호스트의 DNS 조회 실패(`lookup api.upbit.com ... server misbehaving`)로 **녹화기와 AT 1m 수집기가 함께 멈췄다**. AT는 11-28 08시경 한 번에 되메웠고 녹화는 그대로 비어 있다. (c) 녹화(체결·호가)는 **매일 09:00~09:11 KST 사이에 재연결 사건이 한 번씩 있다**(21일, 사건 창 1~10분). 그 창 안에서 호가가 실제로 한 건도 없던 분은 날짜별 0~9분이고 12-04 이후 4~9분으로 길어졌다. 창은 gap 기록~재연결 시각이라 실제 공백보다 길 수 있다. (d) **KRW-LINK는 녹화 파일이 아예 없다.**
3. **녹화 체결은 REST의 부분집합이다.** 녹화에 있는 체결 분봉은 REST에 없는 분이 0이고, 봉인 구간을 뺀 겹치는 분의 약 0.2~0.3%(BTC 53/17,889분)는 REST보다 거래량이 적다(4마켓 모두 녹화 > REST인 분은 0건).
4. **Quantus(BTC) 두 값은 Upbit 일봉으로 재현된다**: 12-05 저가 56,950,000 (12-05T13:10Z 1분봉; 봉인 구간이라 녹화 체결은 읽지 않음), 12-08 종가 63,791,000 (12-08T23:59Z 1분봉 종가 = 다음 봉 시가). 정의 차이는 6절에 정리했다. Quantus 값은 직전 마감 일봉이라 장중 시세(12-09 13:59 KST REST 64,003,000)와 다르다 — 시세 대용으로 쓰지 않는다.
5. **보조 입력(공지·경보 상태, Binance 하락·OI·funding)은 가격만 쓴 모형보다 나은 설명력을 보이지 않았다.** 15분 격자·다음 1시간 수익률/변동폭 표적, 시간순 70/30 분할, 일 단위 블록 부트스트랩 95% 구간이 모든 그룹에서 0을 포함하거나 음수다. 유일한 양의 구간(공지 → 다음 1시간 수익률, +1.80%p, [0.77, 2.72])은 공지 시각을 하루씩 옮긴 위약 검정에서도 0 위의 구간이 여러 개 나와(−4·+1·+3일) 이 양의 결과는 **시점 특이성 확인을 통과하지 못했다**(그래서 설명력으로 인정하지 않는다). **음성 결과**이며 검정 힘이 작다(테스트 8일/4일, 8절).

## 1. 범위와 입력

- 종목: KRW-BTC, KRW-ETH, KRW-SOL, KRW-XRP, KRW-LINK. 창: **2026-11-16T00:00Z ≤ t < 2026-12-09T05:00Z** (33,420분; 일봉은 UTC 날짜 = KST 09:00 시작).
- Upbit 공개 REST(`/v1/candles/{days,minutes/1,minutes/15}`)와 Binance USD-M 공개 REST(`klines`, `fundingRate`, `openInterestHist`)는 `public_http.ENDPOINTS` 허용 목록으로만 호출했다(키·계정·주문 경로는 소켓 전에 거부, 리다이렉트 없음).
- 녹화: pi `/var/lib/fillwire-rec/recordings/upbit/<UTC일>/<마켓>.jsonl[.gz]` 96개 파일(4마켓 × 24일)을 `scan_recording.py`로 읽기 전용 집계(분 단위 호가/체결 건수·체결 OHLCV, gap/connected 기록). hk 6024 봉인 구간(11-30~12-13)은 건수와 공백만 센다. **공개 사항**: 첫 스캔은 봉인 구간 날짜의 체결 가격·수량도 분 단위로 집계했고 그 값으로 12-05 BTC 저가를 한 번 대조했다(체결 재생·성과 평가는 아님). 스캐너를 건수 전용으로 고치고(로더도 봉인 날짜 파일은 내용과 무관하게 건수만 읽는다) 봉인 구간(11-30~12-09) 파일을 다시 스캔해 가격 필드를 폐기했으며, 보고서·집계에는 그 값을 쓰지 않는다. 이 사전 열람은 hk 6024 기록에 남겨 달라는 의미에서 여기 적는다.
- AT: pi PostgreSQL을 `READ ONLY` 트랜잭션 SELECT로만 읽었다(`crypto_candles_1m/1d`, `market_events`, `upbit_symbol_universe`).
- `volume`은 Upbit `candle_acc_trade_volume`(기초자산 수량), 금액은 KRW. 분 단위 비교는 에포크 분 정수로 한다.
- "거래 있는 분"(expected)은 REST 1m에 봉이 있는 분이다. Upbit은 체결 없는 분의 봉을 만들지 않으므로 REST에 없는 분은 `no_trades`이고 공백으로 세지 않는다 (BTC 6분, ETH 68, SOL 413, XRP 5, **LINK 10,430**).

| 종목 | REST 거래 분 | 창 전체 분 | AT 1m 현재 존재 | 녹화에 체결이 있는 분 |
|---|---:|---:|---:|---:|
| KRW-BTC | 33,414 | 33,420 | 19,557 | 31,082 |
| KRW-ETH | 33,352 | 33,420 | 19,511 | 31,022 |
| KRW-SOL | 33,007 | 33,420 | 19,299 | 30,714 |
| KRW-XRP | 33,415 | 33,420 | 19,559 | 31,082 |
| KRW-LINK | 22,990 | 33,420 | 14,043 | 녹화 없음 |

## 2. 갭 표 (수락 기준 1)

열: 분 = 구간 길이(경과 분; 체결 없는 분을 건너뛰고 이어 붙인 구간이라 봉 수보다 클 수 있다), REST 거래 분 = 그 구간 안에서 REST 봉이 있는 분(= 놓친 봉 수; 봉 개수 합계는 이 열을 쓴다), 해당 소스 레코드 = 그 구간 안에서 그 소스가 가진 레코드 수(녹화는 호가+체결 레코드 건수; AT 1m 줄은 0). 사유는 닫힌 어휘: `not_collected` / `no_recording_for_symbol` / `feed_gap_reader_restart`(녹화기 gap 기록과 겹침) / `late_backfill_ingested_after_gap`(지금은 있으나 분 마감 5분 뒤 이후에 저장됨) / `unexplained_no_gap_record`. 구간 10분 미만은 묶어서 개수만 적었다. 전체 구간 목록은 `data/aggregates.json`(`gaps.<종목>.*.largest`).

**AT 1m의 "현재 존재" 줄은 지금은 값이 있으나 실시간으로는 비어 있던 구간이다.** 920분 구간은 수집기 시작 직후 한 번에 채운 것(11-26T07:22Z 적재), 1,876분 구간은 아래 DNS 장애 되메움(11-28T08시경 적재)이다. AT 1m 안에서 REST에 거래가 있는데 AT에 없는 분은 수집 시작 이후 **0건**(`unexplained` 0)이다.

#### KRW-BTC

| 종목 | 소스 | 구간 (UTC, KST) | 분 | REST 거래 분 | 해당 소스 레코드 | 사유 |
|---|---|---|---:|---:|---:|---|
| KRW-BTC | AT 1m | 2026-11-16T00:00Z .. 11-25T14:56Z | 13857 | 13857 | 0 | not_collected (collector 시작 2026-11-25T14:57Z 이전, 1개 조각) |
| KRW-BTC | AT 1m (현재 존재) | 2026-11-27T00:52Z..2026-11-28T08:07Z (KST 11-27 09:52) | 1876 | 1875 | 0 | late_backfill_ingested_after_gap (present now, ingested >5 min after the minute closed) |
| KRW-BTC | AT 1m (현재 존재) | 2026-11-25T15:57Z..2026-11-26T07:16Z (KST 11-26 00:57) | 920 | 920 | 0 | late_backfill_ingested_after_gap (present now, ingested >5 min after the minute closed) |
| KRW-BTC | AT 1m (현재 존재) | 13개 짧은 구간(<10분) | 19 | 19 | 0 | late_backfill_ingested_after_gap |
| KRW-BTC | 녹화 trade | 2026-11-27T00:53Z..2026-11-28T08:08Z (KST 11-27 09:53) | 1876 | 1875 | 211 | feed_gap_reader_restart (DNS lookup failure; ping/pong timeout) |
| KRW-BTC | 녹화 trade | 2026-11-16T00:00Z..2026-11-16T06:06Z (KST 11-16 09:00) | 367 | 367 | 0 | not_collected |
| KRW-BTC | 녹화 trade | 2026-12-04T00:01Z..2026-12-04T00:10Z (KST 12-04 09:01) | 10 | 10 | 0 | feed_gap_reader_restart (ping/pong timeout) |
| KRW-BTC | 녹화 trade | 30개 짧은 구간(<10분) | 80 | 80 | 12 | feed_gap_reader_restart×24, unexplained_no_gap_record×6 |
| KRW-BTC | 녹화 orderbook | 2026-11-27T00:53Z..2026-11-28T08:06Z (KST 11-27 09:53) | 1874 | 1873 | 0 | feed_gap_reader_restart (DNS lookup failure; ping/pong timeout) |
| KRW-BTC | 녹화 orderbook | 2026-11-16T00:00Z..2026-11-16T06:06Z (KST 11-16 09:00) | 367 | 367 | 0 | not_collected |
| KRW-BTC | 녹화 orderbook | 2026-12-04T00:01Z..2026-12-04T00:10Z (KST 12-04 09:01) | 10 | 10 | 0 | feed_gap_reader_restart (ping/pong timeout) |
| KRW-BTC | 녹화 orderbook | 25개 짧은 구간(<10분) | 69 | 69 | 341 | feed_gap_reader_restart×21, unexplained_no_gap_record×4 |

#### KRW-ETH

| 종목 | 소스 | 구간 (UTC, KST) | 분 | REST 거래 분 | 해당 소스 레코드 | 사유 |
|---|---|---|---:|---:|---:|---|
| KRW-ETH | AT 1m | 2026-11-16T00:00Z .. 11-25T14:56Z | 13857 | 13841 | 0 | not_collected (collector 시작 2026-11-25T14:57Z 이전, 1개 조각) |
| KRW-ETH | AT 1m (현재 존재) | 2026-11-27T00:52Z..2026-11-28T08:07Z (KST 11-27 09:52) | 1876 | 1874 | 0 | late_backfill_ingested_after_gap (present now, ingested >5 min after the minute closed) |
| KRW-ETH | AT 1m (현재 존재) | 2026-11-25T15:57Z..2026-11-26T07:16Z (KST 11-26 00:57) | 920 | 919 | 0 | late_backfill_ingested_after_gap (present now, ingested >5 min after the minute closed) |
| KRW-ETH | AT 1m (현재 존재) | 13개 짧은 구간(<10분) | 19 | 19 | 0 | late_backfill_ingested_after_gap |
| KRW-ETH | 녹화 trade | 2026-11-27T00:53Z..2026-11-28T08:08Z (KST 11-27 09:53) | 1876 | 1874 | 85 | feed_gap_reader_restart (DNS lookup failure; ping/pong timeout) |
| KRW-ETH | 녹화 trade | 2026-11-16T00:00Z..2026-11-16T06:06Z (KST 11-16 09:00) | 367 | 367 | 0 | not_collected |
| KRW-ETH | 녹화 trade | 2026-12-04T00:01Z..2026-12-04T00:10Z (KST 12-04 09:01) | 10 | 10 | 0 | feed_gap_reader_restart (ping/pong timeout) |
| KRW-ETH | 녹화 trade | 30개 짧은 구간(<10분) | 79 | 79 | 10 | feed_gap_reader_restart×24, unexplained_no_gap_record×6 |
| KRW-ETH | 녹화 orderbook | 2026-11-27T00:53Z..2026-11-28T08:06Z (KST 11-27 09:53) | 1874 | 1872 | 0 | feed_gap_reader_restart (DNS lookup failure; ping/pong timeout) |
| KRW-ETH | 녹화 orderbook | 2026-11-16T00:00Z..2026-11-16T06:06Z (KST 11-16 09:00) | 367 | 367 | 0 | not_collected |
| KRW-ETH | 녹화 orderbook | 2026-12-04T00:01Z..2026-12-04T00:10Z (KST 12-04 09:01) | 10 | 10 | 0 | feed_gap_reader_restart (ping/pong timeout) |
| KRW-ETH | 녹화 orderbook | 26개 짧은 구간(<10분) | 72 | 72 | 104 | feed_gap_reader_restart×19, unexplained_no_gap_record×7 |

#### KRW-LINK

| 종목 | 소스 | 구간 (UTC, KST) | 분 | REST 거래 분 | 해당 소스 레코드 | 사유 |
|---|---|---|---:|---:|---:|---|
| KRW-LINK | AT 1m | 2026-11-16T00:00Z .. 11-25T14:56Z | 13857 | 8947 | 0 | not_collected (collector 시작 2026-11-25T14:57Z 이전, 1개 조각) |
| KRW-LINK | AT 1m (현재 존재) | 2026-11-27T00:53Z..2026-11-28T08:06Z (KST 11-27 09:53) | 1874 | 1262 | 0 | late_backfill_ingested_after_gap (present now, ingested >5 min after the minute closed) |
| KRW-LINK | AT 1m (현재 존재) | 2026-11-25T15:57Z..2026-11-26T07:15Z (KST 11-26 00:57) | 919 | 641 | 0 | late_backfill_ingested_after_gap (present now, ingested >5 min after the minute closed) |
| KRW-LINK | AT 1m (현재 존재) | 10개 짧은 구간(<10분) | 13 | 13 | 0 | late_backfill_ingested_after_gap |
| KRW-LINK | 녹화 trade | 2026-11-16T00:00Z..2026-12-09T04:58Z (KST 11-16 09:00) | 33419 | 22990 | 0 | no_recording_for_symbol (no recording files exist for this symbol) |
| KRW-LINK | 녹화 orderbook | 2026-11-16T00:00Z..2026-12-09T04:59Z (KST 11-16 09:00) | 33420 | 22990 | 0 | no_recording_for_symbol (no recording files exist for this symbol) |

#### KRW-SOL

| 종목 | 소스 | 구간 (UTC, KST) | 분 | REST 거래 분 | 해당 소스 레코드 | 사유 |
|---|---|---|---:|---:|---:|---|
| KRW-SOL | AT 1m | 2026-11-16T00:00Z .. 11-25T14:56Z | 13857 | 13708 | 0 | not_collected (collector 시작 2026-11-25T14:57Z 이전, 1개 조각) |
| KRW-SOL | AT 1m (현재 존재) | 2026-11-27T00:52Z..2026-11-28T08:07Z (KST 11-27 09:52) | 1876 | 1838 | 0 | late_backfill_ingested_after_gap (present now, ingested >5 min after the minute closed) |
| KRW-SOL | AT 1m (현재 존재) | 2026-11-25T15:57Z..2026-11-26T07:16Z (KST 11-26 00:57) | 920 | 916 | 0 | late_backfill_ingested_after_gap (present now, ingested >5 min after the minute closed) |
| KRW-SOL | AT 1m (현재 존재) | 14개 짧은 구간(<10분) | 20 | 20 | 0 | late_backfill_ingested_after_gap |
| KRW-SOL | 녹화 trade | 2026-11-27T00:53Z..2026-11-28T08:08Z (KST 11-27 09:53) | 1876 | 1838 | 39 | feed_gap_reader_restart (DNS lookup failure; ping/pong timeout) |
| KRW-SOL | 녹화 trade | 2026-11-16T00:00Z..2026-11-16T06:06Z (KST 11-16 09:00) | 367 | 367 | 0 | not_collected |
| KRW-SOL | 녹화 trade | 2026-12-04T00:01Z..2026-12-04T00:10Z (KST 12-04 09:01) | 10 | 10 | 0 | feed_gap_reader_restart (ping/pong timeout) |
| KRW-SOL | 녹화 trade | 30개 짧은 구간(<10분) | 78 | 78 | 6 | feed_gap_reader_restart×24, unexplained_no_gap_record×6 |
| KRW-SOL | 녹화 orderbook | 2026-11-27T00:53Z..2026-11-28T08:06Z (KST 11-27 09:53) | 1874 | 1836 | 0 | feed_gap_reader_restart (DNS lookup failure; ping/pong timeout) |
| KRW-SOL | 녹화 orderbook | 2026-11-16T00:00Z..2026-11-16T06:06Z (KST 11-16 09:00) | 367 | 367 | 0 | not_collected |
| KRW-SOL | 녹화 orderbook | 2026-12-04T00:01Z..2026-12-04T00:10Z (KST 12-04 09:01) | 10 | 10 | 0 | feed_gap_reader_restart (ping/pong timeout) |
| KRW-SOL | 녹화 orderbook | 26개 짧은 구간(<10분) | 75 | 75 | 34 | feed_gap_reader_restart×19, unexplained_no_gap_record×7 |

#### KRW-XRP

| 종목 | 소스 | 구간 (UTC, KST) | 분 | REST 거래 분 | 해당 소스 레코드 | 사유 |
|---|---|---|---:|---:|---:|---|
| KRW-XRP | AT 1m | 2026-11-16T00:00Z .. 11-25T14:56Z | 13857 | 13856 | 0 | not_collected (collector 시작 2026-11-25T14:57Z 이전, 1개 조각) |
| KRW-XRP | AT 1m (현재 존재) | 2026-11-27T00:52Z..2026-11-28T08:07Z (KST 11-27 09:52) | 1876 | 1876 | 0 | late_backfill_ingested_after_gap (present now, ingested >5 min after the minute closed) |
| KRW-XRP | AT 1m (현재 존재) | 2026-11-25T15:57Z..2026-11-26T07:16Z (KST 11-26 00:57) | 920 | 920 | 0 | late_backfill_ingested_after_gap (present now, ingested >5 min after the minute closed) |
| KRW-XRP | AT 1m (현재 존재) | 15개 짧은 구간(<10분) | 21 | 21 | 0 | late_backfill_ingested_after_gap |
| KRW-XRP | 녹화 trade | 2026-11-27T00:53Z..2026-11-28T08:08Z (KST 11-27 09:53) | 1876 | 1876 | 54 | feed_gap_reader_restart (DNS lookup failure; ping/pong timeout) |
| KRW-XRP | 녹화 trade | 2026-11-16T00:00Z..2026-11-16T06:06Z (KST 11-16 09:00) | 367 | 367 | 0 | not_collected |
| KRW-XRP | 녹화 trade | 2026-12-04T00:01Z..2026-12-04T00:10Z (KST 12-04 09:01) | 10 | 10 | 0 | feed_gap_reader_restart (ping/pong timeout) |
| KRW-XRP | 녹화 trade | 30개 짧은 구간(<10분) | 80 | 80 | 2 | feed_gap_reader_restart×24, unexplained_no_gap_record×6 |
| KRW-XRP | 녹화 orderbook | 2026-11-27T00:53Z..2026-11-28T08:06Z (KST 11-27 09:53) | 1874 | 1874 | 0 | feed_gap_reader_restart (DNS lookup failure; ping/pong timeout) |
| KRW-XRP | 녹화 orderbook | 2026-11-16T00:00Z..2026-11-16T06:06Z (KST 11-16 09:00) | 367 | 367 | 0 | not_collected |
| KRW-XRP | 녹화 orderbook | 2026-12-04T00:01Z..2026-12-04T00:10Z (KST 12-04 09:01) | 10 | 10 | 0 | feed_gap_reader_restart (ping/pong timeout) |
| KRW-XRP | 녹화 orderbook | 30개 짧은 구간(<10분) | 80 | 80 | 75 | feed_gap_reader_restart×23, unexplained_no_gap_record×7 |

### 2-1. 녹화 중단 사건(에피소드)

녹화기는 마켓별 파일을 쓰지만 WebSocket 연결은 공유라서 gap/connected 기록이 4마켓에 같다(3,566건 gap 기록 = **118개 에피소드**, 연속 재시도 병합). 사유별 gap 기록: DNS 조회 실패 3,441 · ping/pong 시간 초과 55 · 서버 close frame 29 · 연결 EOF 19 · dial/handshake 2 · 기타 20.

| 사건 | 구간 | 내용 |
|---|---|---|
| 호스트 DNS 장애 | 에피소드 창 2026-11-27T00:52Z → 11-29T00:05Z (재시도 병합; 실제 정지는 11-28T08:08Z까지) | 녹화 orderbook 0건 1,879분(BTC), AT 1m 수집기 동시 정지 |
| 일봉 경계 | 매일 00:00Z 직후(KST 09:00) | ping/pong 시간 초과 후 재연결. 아래 표 |
| 그 밖 | 11-16 06:10·06:50·12:51Z, 11-30 17:50Z(7분, DNS), 11-23 06:17Z, 11-24 13:06Z, 12-03 01:49Z, 12-08 03:48·04:15·05:45Z, 12-09 04:10Z 등 | 2~7분짜리 재연결 |

일봉 경계 사건(BTC; 다른 3마켓도 같은 창). `orderbook 0건 분`은 그 창에서 호가가 한 건도 없던 분 수:

| UTC 일자 | 창(분) | orderbook 0건 분 |
|---|---:|---:|
| 11-17 | 2 | 0 |
| 11-18 | 2 | 0 |
| 11-19 | 2 | 1 |
| 11-20 | 2 | 0 |
| 11-21 | 3 | 2 |
| 11-22 | 3 | 1 |
| 11-23 | 2 | 1 |
| 11-24 | 1 | 0 |
| 11-25 | 2 | 1 |
| 11-26 | 3 | 1 |
| 11-27 | 3 | 1 |
| 11-30 | 2 | 1 |
| 12-01 | 3 | 2 |
| 12-02 | 4 | 3 |
| 12-03 | 4 | 3 |
| 12-04 | 10 | 9 |
| 12-05 | 7 | 6 |
| 12-06 | 5 | 4 |
| 12-07 | 6 | 5 |
| 12-08 | 6 | 5 |
| 12-09 | 7 | 6 |

(11-24는 창 1분(gap과 reconnect가 같은 분), 11-28·11-29는 위 DNS 장애 에피소드에 포함. 날짜 수는 에피소드 기준 21일이다.) 창(분)은 gap 기록부터 재연결까지의 경과 시간이고 호가가 실제로 비어 있던 분은 오른쪽 열이다(11-17·11-18·11-20은 0분, 12-04는 9분; 12-09 사건은 09:03 KST에 시작해 경계 직후다). 따라서 **일봉 종가가 정해지는 09:00 KST 직후에 호가가 비는 날이 있고, 12-04부터 4~9분으로 길어졌다.** 그 날들의 종가 근처 체결 판정에는 녹화만으로 충분하지 않을 수 있어 REST 1분봉을 같이 봐야 한다. 12-04부터 길어진 원인은 이 보고서 범위에서 확인하지 않았다.

### 2-2. 사유 합계 (분)

| 종목 | 녹화 체결: not_collected(11-16 06:07Z 이전) | 녹화 체결: 중단 | 녹화 체결: 설명 없음 | 녹화 호가: 중단 | 녹화 호가: 설명 없음 | 녹화 체결이 없는 분의 REST 거래량 비중: 창 전체 | 같은 비중: 녹화 시작 후 |
|---|---:|---:|---:|---:|---:|---:|---:|
| BTC | 367 | 1,957 | 9 | 1,948 | 5 | 2.98% | 2.45% |
| ETH | 367 | 1,956 | 9 | 1,947 | 9 | 4.61% | 3.99% |
| SOL | 367 | 1,955 | 9 | 1,949 | 10 | 4.56% | 3.68% |
| XRP | 367 | 1,957 | 9 | 1,954 | 10 | 5.51% | 4.54% |
| LINK | — (파일 없음) | — | — | — | — | 100% | 100% |

`unexplained_no_gap_record`(녹화에 gap 기록이 없는데 비어 있는 분)는 마켓당 체결 9분·호가 5~10분이다. 구간 분할이 gap 창 경계(±1분 여유)에서 자르므로 창 가장자리 분이 여기 남는다. 호가 없는 분 중 "원래 조용했다"고 볼 수 있는 분은 없었다(호가는 마켓당 초당 여러 건).

## 3. 기준 간 일치 (가격 기준 vs 실행 판단 기준)

겹치는 분/일에서의 불일치 건수 (거래량 허용오차: 분 1e-8 / 녹화 5e-8 / 일 1e-4).

| 비교 | 종목 | 겹침 | open | high | low | close | volume |
|---|---|---:|---:|---:|---:|---:|---:|
| REST 15m vs REST 1m 집계 | 5종 모두 | 2,226~2,228 봉 | 0 | 0 | 0 | 0 | 0 |
| REST 일봉 vs REST 1m 집계 | 5종 모두 | 23 일 | 0 | 0 | 0 | 0 | 0 |
| AT 1m vs REST 1m | BTC | 19,557 분 | 0 | 0 | 0 | 0 | 0 |
| | ETH / SOL / XRP / LINK | 19,511 / 19,299 / 19,559 / 14,043 | 0 | 0 | 0 | 0 | 0 |
| AT 1d vs REST 일봉 | 5종 모두 | 23 일 | 0 | 0 | 0 | 0 | 0 |
| 녹화 체결 1분 vs REST 1m (봉인 구간 제외) | BTC | 17,889 분 | 18 | 15 | 8 | 9 | 53 |
| | ETH | 17,850 | 16 | 8 | 10 | 5 | 47 |
| | SOL | 17,616 | 16 | 12 | 5 | 6 | 40 |
| | XRP | 17,888 | 12 | 2 | 2 | 3 | 54 |

녹화-REST 거래량 불일치는 4마켓 모두 **REST 거래량 > 녹화 거래량**이다(녹화 > REST인 분 0건; 녹화에 체결이 빠짐). BTC는 53건 중 14건만 호가 0건 분과 이웃해 있고 나머지는 분 안의 소량 체결 누락이며 원인은 확인하지 못했다. 녹화 체결이 REST에 없는 분은 4마켓 모두 0. 가격·수량 비교는 hk 6024 봉인 구간(11-30~12-13)을 뺀 11-16~11-29 분만 쓴다(봉인 구간은 건수만 읽는다).

AT 일봉 적재 지연: 일봉 마감(00:00Z) 후 10분이 넘어 적재된 날이 11-17(5.3h), 11-18(5.4h), 11-27(11.4h), 11-30(5.4h), 12-02(5.3h), 12-03(5.4h)로 5종 모두 같다(23일 중 6일). 값은 틀리지 않았고 적재 시각만 늦다.

## 4. 호출 시점 지연 (AT 1m 적재)

수집기가 정상일 때 분 마감 후 적재까지 p50 12~16초. 마감 5분 뒤 이후에 적재된 봉은 BTC 2,814개(AT 1m의 14.4%; 이 봉들이 걸친 구간 길이는 2,815분): 11-26T07:22Z 첫 적재 시 한 번에 채운 920분과 DNS 장애 되메움 1,876분이 대부분이고 나머지는 19분(13개 구간)이다. **분 봉의 `ingested_at`을 처음 받은 시각으로 쓰면 이 분들은 최대 31시간 일찍 알았던 것으로 보인다** — 시점 정확성이 필요한 분석은 `ingested_at`을 쓰고 `time`을 쓰지 않는다.

## 5. 정의 표 (수락 기준 2 — Quantus 대조)

출처: quantus.kr 공개 페이지 `/signal/stock/KRW-BTC`(표시 12-09 14시 KST 즈음)와 `/signal/signals`(뱃지 정의). robots는 `/signal`을 허용한다. 아래 값은 모두 Upbit 일봉으로 다시 계산했고 Quantus 값은 비교 대상으로만 읽었다.

| 항목 | Quantus 표기 | Upbit 일봉으로 재현 | 일치 |
|---|---|---|---|
| 일봉 경계 | "2026-12-08 종가", "12/9 09:00 기준" | Upbit 일봉 `candle_date_time_utc=2026-12-08T00:00` = KST 12-08 09:00 시작 → 12-09 09:00 종료. AT `crypto_candles_1d.time`도 같은 UTC 일자 | 일치 (날짜 라벨은 시작일) |
| 종가 | ₩63,791,000, −0.65% | 일봉 trade_price 63,791,000, change_rate −0.0065099908 | **일치** |
| 09:00 KST 종가 | (봉 종료 시각 09:00) | 12-08T23:59Z 1분봉 종가 63,791,000 = 12-09T00:00Z 1분봉 시가 = 일봉 종가. 즉 종가는 09:00:00 직전 마지막 체결 | 일치 |
| 일 저가 (12-05) | 기록 범위 하한 ₩56,950,000 | 12-05 일봉 저가 56,950,000, 그 1분(12-05T13:10Z = KST 22:10) 저가도 같음 (녹화는 봉인 구간이라 미사용) | **일치** |
| 기록 범위 상한 | ₩121,000,000 | 2026-04-03부터(250봉) 최고 고가 121,000,000 (05-15). 같은 데이터가 01-01부터 있었다면 143,050,000 (01-14) | 일치 — **Quantus 기록은 04-03에 시작** |
| 고점 대비 | −47.3% / −47.0% / 최대 낙폭 −50.7% | 종가/범위 고가 −47.28%, 종가/최고 종가(120,433,000, 05-10) −47.03%, 종가 기준 최대 낙폭 −50.71% | 일치 |
| 1개월 / 3개월 수익률 | −37.7% / −40.0% | 30봉 전(11-08) −37.74%, 91봉 전(09-08) −40.03% (달력 개월과 같은 날짜) | 일치 |
| 6개월 수익률 | −31.1% | 달력 6개월(06-08) **−32.66%**; 181봉 전 −31.11%, 182봉 전 −31.08% | **불일치(달력 개월은 아님)** — 한 시점으로는 규칙을 확정할 수 없음. 30/91/181(또는 182)봉 전 종가가 세 값에 모두 맞는 조합이지만 추정임 |
| 변동성 | ≈39.8% (365일 연환산) | 로그수익률 표본 표준편차 × √365 = 39.78% (단순수익률은 39.29%) | 일치(로그 수익률) |
| RSI | 값 표시 없음 (문서: RSI(14) Wilder 평활, 과매도 ≤ 30, 반등 = 최근 5일 내 ≤ 28이었고 지금 30~42) | 12-08 종가 RSI(14): Wilder SMA 시드 22.2045, AT `technical_math` ewm 22.2045 (히스토리 04-03부터/전체 모두 소수 7째 자리까지 같음) | 정의 같음. 값 대조는 불가 (BTC 페이지에 숫자 없음). 22.2는 과매도 구간이라 "반등 신호 없음"과 모순 없음 |
| 거래량 | "거래량 폭발 = 오늘 거래량 ≥ 20일 평균 × 1.8" | 기초수량인지 거래대금인지, 오늘이 평균에 들어가는지 페이지에 없음. 최근 60일 중 발화 일수: 기초수량·오늘 제외 13, 기초수량·오늘 포함 11, 거래대금·제외 10, 거래대금·포함 10 | **정의 미확정** — 선택에 따라 60일 중 최대 3일이 달라짐. AT는 `base_volume`과 `quote_volume`을 둘 다 저장 |
| 가격 갱신 | 12-09 오후에도 12-08 종가를 표시 | 장중 REST 1분봉 12-09T04:59Z(13:59 KST) 종가 64,003,000 (+0.33%) | 차이 — Quantus 가격은 마감 일봉이며 장중 호가가 아님 |

차이 요약: (1) Quantus 기록 시작이 04-03이라 "기록 범위"가 Upbit 전체 이력과 다르다. (2) 6개월 수익률은 달력 개월 정의가 아니다. (3) 거래량 정의는 문서만으로 닫히지 않는다. (4) 봉 날짜 라벨은 KST 시작일이고 종가는 다음 날 09:00 KST에 정해진다. AT의 일봉(`time` = UTC 00:00)과 같은 구조다.

## 6. 보조 입력과 시각 필드 (수락 기준 3, 표)

모든 입력은 별도 열로 취급했다. 가격은 Upbit 15분 봉(REST)이다. 15분 격자는 마감 시각 t에 알려진 값만 쓴다(후행 수익률, 앞으로 보지 않음). 거래 없던 15분 슬롯은 LINK에서만 2개였고 직전 종가로 채웠다(거래량 0).

| 입력(열) | 거래소 | 통화 | 제공자 시각 필드 | 우리 수신 시각 | 사용 구간 | 비고 |
|---|---|---|---|---|---|---|
| Binance 하락 `b_r15, b_r1h, b_r4h` | Binance USD-M 무기한 | USDT | kline 시작 시각(+15분 = 마감) | 2026-12-09 단일 REST 조회 (실시간 수집 아님) | 11-16~12-09 (2,228봉/종목) | 하락 = 15분 종가 로그수익률 후행 1·4·16봉 |
| Binance 미결제약정 `oi_chg_1h, oi_chg_4h` | Binance USD-M | 계약 수량(sumOpenInterest) | 시각 스탬프(정시) | 2026-12-09 단일 조회 | 11-18T09Z~12-09T04Z, **1시간 해상도만** (15분 해상도는 12-04T00Z부터 5.2일치만 보존) | 변화 = 정시 값의 로그비 |
| Binance funding `funding` | Binance USD-M | 비율 | fundingTime (8시간) | 2026-12-09 단일 조회 | 11-16~12-09 (종목당 70건) | 마지막 확정 값 |
| Upbit 공지 `n_all_1h, n_all_24h` (직전 1시간·24시간 수신 건수, 봉 마감 *이전*에 수신한 것만) | Upbit KRW 마켓 공지 | — | `provider_created_at` | `first_received_at`(마이크로초 보존) | **88건 중 31건만 실시간 수신**(수신 지연 ≤ 1시간, 연구 컷오프 12-09T05:00Z 이전 수신분, 11-30T01:40Z~). 56건은 11-28T21:30Z(4)·11-29T16:55Z(52)에 과거분을 한꺼번에 적재 | 코인별 건수(`n_sym_24h`)는 뺐다: 내보낸 `symbol`은 현재 값이라 수신 시점의 값을 복원할 수 없다. 5개 코인 자체의 경보·중단 공지는 구간 안 0건(제목에 XRP가 나오는 것은 경품 행사 2건) |
| Upbit 경보 상태 | Upbit KRW | — | `market_event` | `market_event_observed_at` = 2026-12-08T21:15Z **한 시점** | 현재 상태만(이력 없음) | 5종 모두 warning=false, 주의 5유형 전부 false → **변화가 없어 시계열 검정 불가** |

## 7. 가격만 쓴 모형 대비 설명력 (수락 기준 3, 검정)

**고정한 검정**(결과 보기 전): 5종목을 모은 15분 격자 패널. 표적 = 다음 1시간(4봉) Upbit 로그수익률 `fwd_ret`, 또는 다음 1시간 고저 범위 `fwd_range`. 가격만 쓴 모형 = Upbit 후행 15분·1h·4h 수익률, 2시간 실현 변동성, 거래량비(최근 96봉 대비). 보조 모형 = 가격 입력 + 한 보조 그룹. 시간순 앞 70%로 OLS를 맞추고 뒤 30%에서 평균제곱오차를 비교한다. 통계량 = 표본 밖 R² 증가 `1 − MSE(보조)/MSE(가격만)`; **95% 구간(테스트 일을 통째로 복원 추출하는 블록 부트스트랩 2,000회)이 0 위에 있을 때만** 설명한다고 본다.

두 창: **A** = 11-18T10Z~12-09 (OI 이용 가능; 행 9,905, 테스트 8일), **B** = 11-30T02Z~12-09 (공지가 시점 정확한 구간; 행 4,365, 테스트 4일). 가격만 모형의 표본 밖 R²(훈련 평균 대비): A 수익률 −0.7%·범위 +33.7%, B 수익률 +0.8%·범위 +0.6%. 훈련 행은 표적(후행 4봉)이 테스트 구간에 닿지 않도록 분할 시각 직전 1시간을 걷어낸다(purge; 리뷰 지적 반영 후 재계산).

증가율(%p, [95% 구간]):

| 그룹 | A: 수익률 | A: 범위 | B: 수익률 | B: 범위 |
|---|---|---|---|---|
| Binance 하락 | −0.60 [−1.54, +0.87] | −0.81 [−3.46, +0.96] | +0.02 [−0.50, +0.51] | +0.72 [−2.05, +3.94] |
| Binance OI | +0.13 [−0.35, +0.61] | −0.13 [−1.56, +0.85] | −0.53 [−1.73, +0.23] | −0.23 [−0.78, +0.21] |
| Binance funding | +0.12 [−0.23, +0.58] | −2.47 [−4.52, +3.26] | −0.57 [−0.97, +0.52] | −13.84 [−33.25, −4.84] |
| Upbit 공지 | — | — | **+1.80 [+0.77, +2.72]** | −0.84 [−8.07, +2.92] |
| 전부 | −0.27 [−1.86, +1.58] | −3.43 [−5.26, +2.00] | −0.47 [−2.22, +0.11] | −16.31 [−44.98, −5.15] |

**위약 검정(공지 그룹, B 창)**: 공지 수신 시각을 일 단위로 옮겨 같은 검정을 반복. 수익률 증가(%p, 구간): **−4일 +1.39 [0.05, 2.43]** · −3일 +0.11 · −2일 −3.18 · −1일 −1.21 · **0일(실제) +1.80 [0.77, 2.72]** · **+1일 +1.83 [0.95, 3.25]** · +2일 +0.75 · **+3일 +1.30 [0.21, 1.87]** · +4일 −40.75. 옮긴 시각에서도 0 위의 구간이 나오므로(−4·+1·+3일) 실제 시각의 양의 결과는 **시점 특이성 확인을 통과하지 못했다.** 각 구간은 가격만 모형 대비 이득이며 "실제 − 위약" 차이나 위약 분포에서 낸 귀무 구간이 아니므로, 이 검정은 "공지 시각 정보가 없다"를 증명하지 않는다 — 시점 효과가 있다는 주장을 뒷받침하지 못한다는 뜻이다. 따라서 설명력으로 인정하지 않는다. 검증된 위약 비교(진짜−위약 차이의 블록 부트스트랩)는 하지 않았다.

**하락 조건부**(A 창): Upbit 1시간 하락 ≤ −2%인 행 193개(12일). 그중 Binance도 같이 하락한 행 176개의 다음 1시간 평균 수익률 −0.146%, Upbit만 하락한 17개 −0.324%. 차이의 95% 구간 [−0.40%, +0.99%]는 0을 포함한다.

**판정: 음성.** 어느 보조 입력도 가격만 쓴 모형 위에 표본 밖 설명력을 더하지 않았다. 일부 그룹은 (특히 B 창 funding·전부) 구간이 0 아래로 나온 것은 짧은 테스트(4일)에서의 과적합이다.

## 8. 한계

- 검정 힘: 테스트 8일/4일, 5종목은 강하게 같이 움직여 유효 표본이 더 작다. 구간 상한(+1~3%p)보다 작은 효과는 배제하지 못한다. 가격만 모형의 수익률 R²가 0에 가까워 "수익률은 예측 불가"라는 사전 사실과 일치한다.
- 다중 비교: 그룹 × 표적 × 창 20여 개 중 표면상 유의 1건이 위약 검정에서 무효였다. 별도 보정은 하지 않았다.
- Binance 값은 한 번의 사후 조회라 "처음 받은 시각"이 아니다(개정 가능성 낮음). OI 15분 이력은 5.2일뿐이라 1시간 해상도로 썼다.
- 경보 상태는 이력이 없어 검정에서 빠졌다. 공지는 시점 정확한 표본이 31건·0건(5코인 직접)뿐이다.
- 녹화-REST 소량 거래량 누락 원인, 12-04부터 길어진 일봉 경계 중단 원인은 미확인이다.
- Quantus RSI 숫자는 공개 BTC 페이지에 없어 정의만 대조했다.
- 녹화 스캔은 `scan_recording.py`를 pi에서 `nice -n 19`로 실행했다(12-09 파일은 컷오프 시점에 진행 중이라 05:00Z 이후 분은 버렸다).

## 9. 재현

```sh
# 공개 REST (키 없음)
uv run python -m research.upbit_data_recon.pull --out "$DATA/pub"
# 녹화 집계: pi에서 (일·마켓마다) 읽기 전용
ssh pi 'sudo nice -n 19 python3 -I - 2026-11-16 KRW-BTC' < research/upbit_data_recon/scan_recording.py > "$DATA/raw/2026-11-16.KRW-BTC.json"
# AT 덤프: pi PostgreSQL READ ONLY (아래 SELECT 4개 → $DATA/db_1m.psv, db_1d.psv, notices.psv)
uv run python -m research.upbit_data_recon.run --data "$DATA" --out research/upbit_data_recon/data/aggregates.json
```

AT 덤프는 `bash research/upbit_data_recon/export_at.sh "$DATA"`가 만든다. 한 번의 내보내기는 `$DATA/at/<UTC 시각>/` 한 세대이고 포인터 `$DATA/at/current`는 모든 쿼리가 성공한 뒤에만 원자적으로 바뀐다; `run.py`는 시작할 때 포인터를 한 번 풀어 그 세대를 해시하고 읽는다(`ssh pi`, 각 SELECT는 `BEGIN READ ONLY; SET LOCAL statement_timeout='60s'; …; ROLLBACK;`). 파일과 열 순서는 로더가 읽는 그대로다:
`db_1m.psv` = `venue_symbol|em|open|high|low|close|base_volume|trade_count|ing`, `db_1d.psv` = `venue_symbol|day|open|high|low|close|base_volume|quote_volume|is_closed|ing`, `notices.psv` = `source|source_event_id|symbol|symbols|provider_created|published|first_rx|bf|kind|title`(`kind`는 `raw_payload_json.notice_kind`). 시각은 오프셋 없는 UTC 문자열(`first_rx`는 마이크로초 포함)이고(로더는 오프셋이 있으면 UTC로 변환하고 없으면 UTC로 읽는다), `trade_count`는 비어 있다.

hk 6024 봉인 구간(11-30~12-13)의 녹화 파일은 `scan_recording.py`가 **레코드 건수만** 센다(가격·수량을 읽지 않음). 그래서 Quantus 대조(5절)는 녹화가 아니라 공개 일봉·1분봉만 쓴다.

입력 해시는 `aggregates.json`의 `inputs_sha256`. 테스트: `tests/research/upbit_data_recon/` (44개).

## noticed but not touched

- AT 1m 수집기의 첫 행이 한국 날짜 시작(11-25T15:00Z)보다 3분 앞선 14:57Z부터 있다 (페이지 경계로 보임, 손대지 않음).
- `upbit_symbol_universe.market_event`는 현재 값만 저장해 경보 이력을 재구성할 수 없다.
- 녹화 gap 사유 문자열이 300자로 잘려 저장되는 `kind":"gap"` 줄(스캔 단계에서 300자 절단)은 분류에 충분했으나 원문은 보존하지 않았다.
- 녹화 디렉터리에 KRW-USDT는 있으나 이번 5종 범위가 아니어서 읽지 않았다.
