# KR trading flags and #925 list vs a Toss snapshot (hk 7348)

Read-only difference report. It compares the stored 6503 flags
(`kr_symbol_trading_flags`) and the #925 after-market list
(`krx_after_market_eligibility`) with an unofficial Toss stock-flags snapshot and
a rule-level candidate file. It writes nothing. It never replaces the #925 list.

## Run

```bash
uv run python -m scripts.diagnose_kr_trading_flags_toss \
  --snapshot ~/work/herdr-artifacts/krx-short-balance/toss_stock_flags_20261129.csv \
  --candidates ~/work/herdr-artifacts/krx-short-balance/krx_aftermarket_candidates_20261129.csv \
  --first-n 20
```

- The database is reached through the normal app settings. The run opens a
  `READ ONLY` transaction with an 8 s statement timeout and issues SELECTs only.
- Exit 0: report printed on stdout (JSON). Exit 1: `invalid_input` (the snapshot
  or candidate file cannot be read exactly, with the reason and no path) or
  `unavailable` (database read failed, with the error class only).
- `--first-n` bounds the printed rows per list (1..500). Totals are always full.

## Input rules

- The Toss export writes each KR code as `A` + the six-character KRX short code
  (`A000390`). The rule matches `normalize_krx_after_list_symbols`. A row whose code
  is not a KR short code after that rule is counted in `invalid_code_rows` and
  skipped. Any other defect (missing column, a boolean that is not `True`/`False`,
  a duplicate code) fails the whole run.
- Halt value = `tradingSuspended` OR `krxTradingSuspended`.
- Delisting value = `clearance`. The reading of this column as 정리매매 is an
  assumption to check against the snapshot.
- `nxtSupported`, `nxtTradingSuspended` and `riskLevel` are not read. NXT
  eligibility is not compared by this report.

## Reading the output

`stored_flag_agreement.categories.<trading_halt|delisting_trade>.counts`:

| class | meaning |
|---|---|
| `agree_flagged` / `agree_clear` | stored and snapshot agree |
| `disagree_stored_flagged_snapshot_clear` | 6503 says flagged, snapshot says clear |
| `disagree_stored_clear_snapshot_flagged` | 6503 says none, snapshot says flagged |
| `stored_unmapped` | stored state is `unmapped`; no conclusion |
| `unknown_no_stored_row` | no 6503 row. This is unknown, never `none` |
| `unknown_stale_stored_row` | 6503 row older than 96 h; treated as unknown |

`disagreements` lists the first `--first-n` disagreements per category. Each
carries the stored state, its observation time and the snapshot value.

`list_vs_candidates`:

- `in_list_not_candidate`: on the #925 list but absent from the candidate file.
- `candidate_not_in_list.by_reason`: one primary reason per candidate the list
  omits. Precedence: `management`, `alert` (warning or risk), `halt`,
  `delisting_trade`, `spac`, `not_common`, then `unexplained`. Caution (투자주의)
  is a label, not a reason. The stored 6503 reasons come from the screener gate, so
  stale rows are treated as unknown here too.
- `krx_after_list.state`: `not_imported` means the list is empty. Every candidate
  is then not-in-list. Read that as "no list", not as a finding.

## Read-only checks (desk)

```sql
-- Freshness of the stored flags the report reads.
SELECT category, source, count(*) AS rows, max(observed_at) AS newest
FROM kr_symbol_trading_flags GROUP BY category, source ORDER BY 1, 2;

-- Freshness of the #925 list.
SELECT count(*) AS rows, min(list_asof) AS oldest, max(list_asof) AS newest
FROM krx_after_market_eligibility;
```

## Limits

- The Toss snapshot is an unofficial web export. A disagreement is a lead to check
  against KRX or the company, not a verified fact.
- Only KR short codes are compared. Codes that are not six KR characters after the
  `A` rule are counted and skipped, not guessed.
- The report is a point-in-time read. Rerun with a new snapshot to update it.
- It does not write to 6503, to the #925 list, to the screener, or to any order,
  approval or ledger table. Scheduling it is not part of this change.
- Offline checks on the 2026-11-29 files (no database) gave 2,770 snapshot rows and
  2,655 candidate rows, with every flag unknown. The database-backed agreement
  counts come from the first run on the desk host.
