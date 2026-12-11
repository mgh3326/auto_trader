These bounded Naver response fixtures preserve the field names and decimal-string shapes in the hk 6786 source brief. They are fixed test inputs; tests never call Naver.

hk 8034 fixtures (recorded 2026-12-01/02 from public, unauthenticated Naver endpoints; source repo mgh3326/finance-ref-analysis@de61e9f, `extracted/naver-live-2026-12-01/`):

- `trend_time_krx_kospi.json` — four snapshots (12:45, 12:46, 15:12, 15:13 KST) of `GET /api/domestic/market/trend/time?tradeType=KRX&marketType=KOSPI`, trimmed from the recorded 100-snapshot list. Shape: list of `{bizdate, time, netAmounts[12]}`.
- `daily_tentative_krx_kospi.json` / `daily_confirmed_krx_kospi.json` — the 2026-12-01 KRX/KOSPI `trend/daily` row. Buy/sell amounts and quantities are the recorded capture; `diffValue` is overlaid with the recorded 18:30 value (tentative) and the recorded 2026-12-02 09:42 value (confirmed) from `convergence_post1830_183009.json` and `convergence_next0800b_094214.json`. Six group codes (1000, 5000, 7100, 9000, 9001, 8000) differ.

`market_snapshot_pages.json`은 2026-12-11 Naver `marketValue` KOSPI·KOSDAQ 실응답에서 종목 네 개와 사용 필드만 발췌했다. 테스트용 페이지 분할과 `totalCount`만 조정했다.
