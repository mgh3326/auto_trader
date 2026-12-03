# TREND-TSMOM-v1 라운드 증거 보고 (hk 7270)

- 작성일: 2026-12-03
- 대상: Binance USD-M Futures Demo의 TREND-TSMOM-v1 (`at-trend-demo`)
- 근거 문서: `decision/2026-12-03/at-parallel-horizon-experiments`, `evidence/2026-12-03/tv-backtest-trend-tsmom-v1`
- 재현 도구: `scripts/trend_round_report.py` (읽기 전용, 파일·DB 쓰기 없음)

## 1. 이번 작업의 범위와 현재 상태

이 워커 세션은 운영 PostgreSQL(pi)을 읽지 않았다. 작업 규칙이 운영 DB 접근을 금지하기 때문이다.
따라서 아래 표의 실제 라운드 값은 모두 **보류(pending)** 다. 최신 라운드가 종료됐는지도
이 보고서에서 확정하지 않는다. 종료된 라운드가 확인되면 운영자가 §4 명령으로 보고서를 만들고,
그때 `scripts/strategy_registry.py record-mock` 명령을 별도로 준비한다. 이번 PR에는 그 명령을 넣지 않았다.

이번에 만든 것은 다음 두 가지다.

1. `scripts/trend_round_report.py`: 저장된 상태에서 한 라운드를 신호 → 진입 → 보유 → 청산 → 실현손익 순서로 추적한다.
   거래 가격, 마크 가격, 펀딩, 수수료를 **서로 다른 필드**로 분리해 보여 준다.
2. 펀딩 대조: `--archive-root`를 주면 hk 7259 아카이브의 펀딩 정산 이력과 브로커 `FUNDING_FEE`를 비교한다.

## 2. 필드별 출처와 한계

| 항목 | 출처 | 값의 의미 | 한계 |
|---|---|---|---|
| 거래 가격 — 진입 평균 | `binance_trend_signals.entry_price` | 체결 증거의 평균가 | 체결 시각은 저장되지 않음 |
| 거래 가격 — 청산 평균 | `binance_trend_intents`(reduce_only) 가중 평균 | 청산 leg 실체결가 | 부분 청산 시점 미기록 |
| 마크 가격 | hk 7259 `um_markPriceKlines_1h` | 시각이 시작하는 1시간 봉의 **시가** (정산 시각 = 봉 시작 정시) | 체결 시각은 근사(아래) |
| 펀딩 — 브로커 | `review.binance_usdm_income` `FUNDING_FEE`(attribution=matched) | 브로커가 보고한 펀딩 | 신호 창 밖 행은 제외 |
| 펀딩 — 아카이브 대조 | hk 7259 `fundingRate` 정산 | 정산 시각마다 `-부호×수량×마크×요율` | 부분 청산은 시점을 알 수 없어 보류; 구간에 정산이 없는데 구간이 한 펀딩 주기 이상이면 `archive_coverage_missing`으로 보류 |
| 수수료 — 상태 추정 | `binance_trend_signals.fees_usdt` | 테이커 요율로 추정한 값 | 브로커 실수수료가 아님 |
| 수수료 — 브로커 | `binance_usdm_income` `COMMISSION` | 자산별 합계 | 자산이 USDT가 아닐 수 있음(BNB 등) |
| 실현손익 — 가격차 | `binance_trend_signals.realized_pnl_usdt` | (청산가−진입가)×청산 수량, 수수료 제외 | 펀딩·수수료 미포함 |
| 실현손익 — 브로커 | `binance_usdm_income` `REALIZED_PNL` | 브로커 보고 손익 | 라운드 종료 후에만 의미 있음 |

**체결 시각 근사 (중요):** `entered_at`은 예약 시각(체결 이전일 수 있음), `exit_at`은 청산 결정
시각이다. 그래서 진입 마크는 `entered_at`이, 청산 마크는 `exit_at`이 속한 1시간 봉으로 잡는다.
정확한 체결 시각은 현재 저장되지 않으므로 보류 필드 `fill_timestamps`로 남긴다.

**펀딩 원장 귀속:** 저장된 `signal_key`/`attribution` 열은 최초 관측 증거일 뿐이다. 보고서는 `binance_usdm_income` 행을 종목과 시각으로 다시 귀속한다(`attribute_stored`, 같은 종목 창 중 `entered_at`이 가장 늦은 창이 이긴다). 그래서 신호 창이 나중에 증명된 행도 빠지지 않는다.

**펀딩 기대치 공식:** 롱(BUY)은 `expected = -qty × mark × rate`, 숏(SELL)은 부호가 반대다.
`qty`는 라운드 전체 진입 수량이며, 부분 청산이 있으면 정산 시점의 수량을 알 수 없어
`partial_exit_timing_unknown`으로 기대치를 비운다. 0으로 채우지 않는다.

## 3. 현재 라운드 상태 (이 워커 세션에서 확정 불가)

| 필드 | 값 | 상태 |
|---|---|---|
| 최신 신호 `signal_key` | 확인 안 됨 | pending: 운영 DB 조회 필요 |
| 라운드 종료 여부 | 확인 안 됨 | pending |
| 거래 가격 — 진입/청산 | 확인 안 됨 | pending |
| 마크 가격 | 확인 안 됨 | pending: `--archive-root` 필요 |
| 펀딩 — 브로커 / 아카이브 차이 | 확인 안 됨 | pending |
| 수수료 — 상태 추정 / 브로커 | 확인 안 됨 | pending |
| 실현손익 — 가격차 / 브로커 | 확인 안 됨 | pending |
| 체결 시각 | 저장되지 않음 | pending (구조적) |

## 4. 재현 방법 (운영자 실행)

읽기 전용 DSN을 환경변수로 준다. 쓰기 권한이 없는 역할을 쓴다.

```bash
DATABASE_URL=<읽기 전용 PostgreSQL DSN> \
  uv run python -m scripts.trend_round_report --latest \
  --archive-root <hk 7259 아카이브 루트> --format md
```

- `--latest`는 `entered_at`이 가장 최근인 신호를 고른다(종료 여부 무관). 특정 라운드는 `--signal-key`.
- 출력은 표준 출력뿐이며 파일을 쓰지 않는다. 종료 코드 0 정상, 1 라운드 없음 또는 읽기 실패, 2 사용법 오류.
- 라운드가 아직 열려 있으면 보고서가 `open` 상태로 나오고 `exit_fill` 등을 보류로 표시한다.

## 5. 검증

- `uv run --all-groups pytest tests/scripts/test_trend_round_report.py`: 22 passed (합성 픽스처, DB·네트워크 없음).
  닫힌 라운드의 가격·마크·펀딩·수수료 분리, 펀딩 기대치 계산 정확도, 개방 라운드·부분 청산·마크 결측·
  브로커 누락 정산의 보류 처리, 미진입 라운드, 쓰기 없음의 정적 검사, CLI 사용법을 검증한다.
- `ruff check` / `ruff format --check`: 통과.
- CI 샤드: `tests/scripts/test_trend_round_report.py`를 `ci_shards/shard-3.txt`에 한 번 등록했다.
  정렬 검사는 통과했다. 전체 exact-cover 검사에서 나온 stale 항목 4개는 이 PR과 무관하다
  (`tests/services/research/*` 수집 오류, 로컬 환경 기준).

## 6. 알려진 한계

- 이번 증거는 합성 픽스처로만 검증됐다. 실제 펀딩 대조 결과와 라운드 값은 운영자 실행 전까지 없다.
- 아카이브 펀딩 이력이 신호 창 전체를 덮는지는 실행 시 확인해야 한다. 덮지 않으면 `missing_in_broker`/`extra_in_broker`로 드러난다.
- 마크는 정시 봉의 시가다. 정산 순간의 마크와 같지만, 체결 순간의 마크는 아니다(체결 시각 미기록).
- 이 보고서는 전략 변경이나 라이브 P4 판단이 아니다(범위 밖).
