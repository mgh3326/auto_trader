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

- Cutover order (hk 8730) — the gate before promotion, in this order (design `docs/design/8730-data-model.md` §5):
  1. Apply migration `20261211_hk8730_fin_data` (the old image keeps serving the old tables); confirm the five new tables are empty.
  2. Stop every legacy FnGuide write path and drain it: pause this DAG, stop the on-demand symbol-context collection (`RESEARCH_MINUTES_INGEST_ENABLED` off or the old API stopped), no manual `scripts.collect_fnguide_consensus`; no running collector container, no session writing the old tables, `max(fnguide_snapshots.created_at)` no longer moving.
  3. In a one-off container of the image to be promoted: `scripts.backfill_financial_data --commit` (replay against the empty target; rerun after an interruption).
  4. Verify: `scripts.backfill_financial_data` (dry run) exits 0 (`missing_in_target`, `conflicting_in_target`, `missing_confirmations`, `missing_estimates` all 0; `commit_unproven` and `cells_unproven` are recorded), and `scripts.kr_screener run --all --date D --cutoff C` (dry run) gives the same FnGuide inputs on the old and the new image for a recent day, a month ago and a quarter rollover. A page-day merely existing is not verification.
  5. Promote the image. The DAG and the on-demand path stay closed.
  6. Unpause this DAG and reopen the on-demand path: from here only the new writer writes.
  If verification fails, do not promote; the old image and old collector can be reopened as they were.
