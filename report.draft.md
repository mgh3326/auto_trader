# hk 8354 working notes — US live level plans + toss_live issuance

## Invariant table (goes into the PR body)

| # | Invariant | Where enforced |
|---|---|---|
| I1 | A `us` plan row is `account_type=live`, `mock_only=false` **if and only if** its plan strategy is `live` for registry market `us` at build time; otherwise `mock`/`true`. | `rules._mock_only` + `producer` live-strategy set |
| I2 | `us_day` plans stay `mock_only=true` (only `us` gained the live gate; `us_day` keeps `mock`). | `vocabulary.LIVE_ELIGIBLE_MARKETS` / `_mock_only` |
| I3 | No registry / registry read failure ⇒ every `us` plan is mock (fail-closed). | `readers.live_strategy_ids` returns empty on absent view/error |
| I4 | Toss live issuance binds `market=us`, `venue=US`, `session=us_regular`, `account=toss_live`. | `level_plan_issuer.SCOPES["toss_live"]` |
| I5 | Toss intents carry integer quantities and absolute prices; money fields hold whole USD cents. | `TossLiveLevelPlanIntentV3` + `check_row` cents parse |
| I6 | Cash unknown (Toss `buying-power` unreadable/malformed) refuses `cash_unknown`; never read as 0. | `TossCashReader` + funding round |
| I7 | A superseded plan version issues nothing for the account. | existing `plan_version_stale` path, per-account meta read |
| I8 | A prior order of the same (account, symbol, venue) settles only on a Toss order-detail terminal verdict (`FILLED`/`CANCELED`/`REJECTED` with `filledQuantity`) **and** agreement with `execution_ledger_in_effect`. ACK + empty ledger is **not** zero, so the symbol stays unsettled. | `toss_live_final_fill` + `TossLiveFacts` |
| I9 | The route derives the account server-side from the stored row; the body can never name one. | `level_plan_issue_http.issue_version` |
| I10 | KR issuance, envelope, caps and loss-sell guard are unchanged; both live env gates stay off. | untouched code + gate constants |
| I11 | New refusal vocabulary is closed and each code has a test. | `REFUSAL_CODES` pin test |

## Decisions

- Plan strategy id is `level_plan.<rule_version>` (issuer `RULE_PREFIX`). The producer marks a `us` candidate live-eligible only when that strategy is `live` for `us`.
- level_plans may not import `app.services.execution_intent_gateway` (static guard), so the prefix is defined once in `level_plans.vocabulary` (`PLAN_STRATEGY_PREFIX`) and the issuer imports it from there.
- Money units: the shared `*_krw` columns hold whole KRW for KR rows and whole USD cents for `toss_live` rows (documented on both schema classes and in the contract). No migration for column names.
- Toss settlement evidence needs a recorded final-fill fact (append-only table) read by the issuer facts; a record-only manual CLI mirrors the KIS one.

## TODO
