# KR program-trading fixtures (hk 8035)

- `trend_program_date_krx_kospi_20261201.json`: a recorded, unmodified `trendProgram` DATE page
  (tradeType KRX, krxMarketType KOSPI, startIdx 0) from
  `mgh3326/finance-ref-analysis@de61e9f`, `extracted/naver-live-2026-12-01/naver_program_capture.json`.
  Only the `_source` header was added. All 30 rows satisfy buy − sell = pure net.
- `trend_program_time_synthetic.json`: SYNTHETIC. The TIME periodType response shape has not been
  observed; this page exercises the parser (valid rows, a malformed time-less row, a row whose net
  does not reconcile, and an other-date row). Replace it with a recorded page once one exists.
