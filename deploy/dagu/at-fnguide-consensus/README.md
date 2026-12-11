# at-fnguide-consensus (hk 6508)

Copy, NOT registered. The repository does not register this DAG; the design
session registers it after the PR merges and the migration
`20261125_hk6508_fnguide` is applied.

- Source: public `wcomp.fnguide.com/CompanyInfo/{Consensus,Invest,Finance}`
  (operator decision `decision/2026-11-25/at-public-scraping-fnguide`).
- Universe: active KOSPI/KOSDAQ stocks with `security_type='STOCK'`.
- Pacing: 2 concurrent requests, about 1 request per second overall.
- Writes (hk 8730): every item the page gives, as item × period values in `financial_statement_values` / `consensus_estimates`, with a per-page `collection_observations` row and `analyst_reports`; insert-only and revisioned; a same-day rerun writes 0 rows. The old `fnguide_*` tables are no longer written; `scripts.backfill_financial_data` copies their history (dry run by default).
- Manual smoke: `uv run python -m scripts.collect_fnguide_consensus --symbols 005930,000660,028300 --dry-run`.

- Cutover order (hk 8730): migration -> (optional pre-backfill) -> pause this DAG -> promote the image -> `scripts.backfill_financial_data --commit`, then a dry run must report `missing_in_target: 0` -> unpause. No collector writes between the pause and the unpause. Promoting with empty new tables, or letting a collector write before the final copy, drops or reorders the FnGuide inputs.
