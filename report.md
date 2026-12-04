# hk 8354 — US live level plans and `toss_live` issuance

PR: https://github.com/mgh3326/auto_trader/pull/2975
Head at READY: 4560fc797cce0c8a3e70eb30f72e6cb6f6043117 (verified against the live PR head)

## What shipped

1. **Level plan `mock_only` for market `us`** (`level_plans/vocabulary.py`, `rules.py`, `producer.py`,
   `readers.py`): `ALWAYS_MOCK_MARKETS` no longer contains `us`; a `us` (regular-session) plan is
   `account_type=live`, `mock_only=false` only when its plan strategy (`level_plan.<rules version>`) is `live`
   for registry market `us` at build time. The producer reads that once per batch and fails closed (absent
   view / error ⇒ mock, with a batch warning). `us_day`, `binance`, `kr`, `kr_nxt` unchanged.
2. **`toss_live` issuance** (`schemas/execution_intent.py`, `models/execution_intent.py`, migration
   `20261204_hk8354_toss_live_intent.py`, `execution_intent_gateway/{level_plan_issuer, level_plan_source,
   level_plan_funding_io, level_plan_issue_http, live_authority, plan_binding, store, toss_live_final_fill}.py`,
   `routers/execution_intent_gateway.py`): live US regular rows are issued for `toss_live` /
   `us` / `us_regular` v3 intents through the route, account derived server-side. Whole USD cents in the
   shared `*_krw` fields (sub-cent prices refused, never rounded), whole shares, registry market `us`, XNYS
   regular session as the expiry bound, Toss orderable cash in cents (unknown ≠ 0), and settlement only on
   terminal Toss order detail (FILLED/CANCELED/REJECTED with `filledQuantity`) agreeing with
   `execution_ledger_in_effect`; ACK + empty ledger stays unsettled.

## Acceptance

- `uv run pytest tests/services/level_plans tests/services/execution_intent_gateway -q` → **2407 passed**
  (before the final `origin/main` merge; the Toss and level-plan files were re-run after the merge:
  497 passed). Covers: us mock without a live registry entry / live with one, us_day unchanged, Toss
  refusals (non-live strategy, unknown USD cash, fractional quantity, superseded version, ACK+empty ledger),
  terminal-detail + ledger settlement, KR/kis_live issuance unchanged.
- Invariant table (I1–I13) in the PR body; `ruff check` + `ty check` clean on the changed tree; the two new
  test files are in `ci_shards/shard-2.txt` once each; migration additive (two CHECK swaps + one
  trigger-function swap, no new grant, refusing downgrade); contract text updated in
  `docs/agent-contracts/market-data-and-screener-contracts.md` and
  `docs/agent-contracts/broker-and-ledger-contracts.md`.

## Noticed but not touched

- The hk 8243 Toss forwarder is still not wired into the gateway (`decide` allows live only for KIS), so a
  stored Toss intent has no send path yet; both live gates stay off. That wiring is the task's follow-up.
- `us` watchlist/registry budget semantics (hk 7454), `kis_live` NXT (hk 8288), the hk 7788 Factortrail reader
  list and the hk 8012 scoring-status board follow-up are untouched.
- No Dagu/scheduler registration, no broker calls, no production DB access.

## Tests run locally (worktree only; DB round-trips left to CI)

- `tests/services/level_plans` + `tests/services/execution_intent_gateway` (acceptance command).
- `tests/routers/test_level_plans.py`, `tests/contracts/` (level-plans v2 contract).
- `ruff check`, `ty check` on the changed modules.
