# Order Proposals Runbook (ROB-816)

## Purpose

`review.order_proposals` + `review.order_proposal_rungs` is the SOT (source-of-truth)
ledger for **proposed** orders awaiting human approval or the default-off
ROB-871 resting-order policy, prior to any broker submission. It replaces
ad-hoc "propose in chat, submit blind" flows with a
persisted, replayable record: one `order_proposals` row per proposal group
(symbol/side/market/account context + thesis/rationale), and one or more
`order_proposal_rungs` child rows (one per execution ladder rung — price/qty
pair) tracking each rung's own execution lifecycle independently.

This runbook covers the deployed ROB-816 foundation through native Toss
proposal execution and ROB-858 Toss loss-cut/reconcile convergence:

- **PR 1** — data model + pure state machine + service + three read/create
  MCP tools (`order_proposal_create`/`get`/`list`). Merged as
  [#1491](https://github.com/mgh3326/auto_trader/pull/1491) and deployed on
  `main`/production.
- **PR 2** — the Telegram button-approval flow documented in the
  "Telegram Approval" sections below (bot setup, webhook receiver,
  click-time revalidation, safety boundaries, live smoke, troubleshooting,
  evidence template). Merged as
  [#1490](https://github.com/mgh3326/auto_trader/pull/1490) and deployed on
  `main`/production; Linear records the Telegram activation smoke as deployed.
- **PR 3a** — loss-cut approval bindings, proposal expiry/void safety, and
  bounded Telegram rejection reasons. This slice adds
  `order_proposal_void` and the four nullable loss-cut columns documented
  below. Merged as
  [#1497](https://github.com/mgh3326/auto_trader/pull/1497) and deployed on
  `main`/production.
- **PR 3a-2 + PR 3b** — fail-closed Telegram submit identity binding, Upbit
  loss-cut support, and native Toss proposal preview/submit routing.
- **PR 3c / #1498** — generic live-ledger proposal-rung projection.
- **ROB-858** — opens `toss_live × equity_kr|equity_us` loss-cut only after
  adding shared ROB-800 guards, Toss audit fields, broker-evidence projection,
  and a terminal-row repair sweep. The canonical GO rationale and risks are in
  [`docs/plans/2026-07-13-rob-858-toss-losscut-decision.md`](../plans/2026-07-13-rob-858-toss-losscut-decision.md).
- **ROB-870** — adds a durable Telegram `전체 승인` summary for eligible
  manual proposals. It preserves every proposal's individual buttons, nonce,
  audit, fresh revalidation, and result message; a batch is only a single-use
  trigger over those existing approval paths. See the
  [ROB-870 design](../superpowers/specs/2026-07-14-rob-870-telegram-batch-approval-design.md)
  and [implementation plan](../superpowers/plans/2026-07-14-rob-870-telegram-batch-approval.md).

There is still **no**
`order_proposal_approve` / `order_proposal_submit` MCP tool in any slice —
the only paths from a proposal row to a live broker order are the Telegram
button flow and ROB-871's independently default-off resting-class dispatch.

See the full design in
[`docs/plans/2026-07-10-rob-816-order-proposals-telegram-approval-implementation-plan.md`](../plans/2026-07-10-rob-816-order-proposals-telegram-approval-implementation-plan.md).

---

## Safety Boundaries

- **Writes only via `OrderProposalsService`** (`app/services/order_proposals/service.py`).
  `OrderProposalRepository` is imported only by its owning service module — an
  AST guard test (`tests/services/order_proposals/test_no_repository_imports.py`)
  enforces this. Direct SQL INSERT/UPDATE/DELETE against `review.order_proposals`
  / `review.order_proposal_rungs` is not permitted.
- **Watcher read/create seam.** A watcher candidate that can create an order
  proposal must call `inspect_watch_to_order_scope(symbol, market,
  account_mode, broker_account_id, action="place")` and keep the same service
  instance plus uncommitted transaction through
  `create_proposal_in_watch_to_order_scope(inspection, ...)`. The scope is
  exactly symbol, market, account mode, and broker account; the service takes a
  nonblocking transaction advisory lock before its rung-level read. A false
  `lock_acquired`, any returned active group, a changed transaction, a changed
  scope, or a consumed reservation means zero creates. The returned groups
  include every rung state, because a group marked `superseded` can still have a
  `resting` rung. Commit or rollback releases the lock. Existing
  `create_proposal` callers remain unchanged and are not this seam.
- **Reserve-net consumer seam readiness.**
  `SupportReserveNetConsumer.consume` verifies at runtime that its supplied
  object exposes both public watcher-scope operations. For each selected
  proposal it inspects the distinct legacy `broker_account_id=None` scope and
  then the canonical four-axis scope, requires both locks and empty results,
  and calls the companion create using the still-open same service transaction.
  A missing method, unavailable lock, active group, or uncanonical account id
  means zero creates. Merely importing the service API or observing a
  best-effort list is not readiness to create. The remaining manual-create
  race and its operating constraint are documented in
  `support-reserve-net-consumer.md`.
- **Proposal persistence precedes every broker mutation.**
  `order_proposal_create` first commits the intended order. With
  `ORDER_PROPOSALS_AUTO_APPROVE=false` (default), creation does not submit.
  When the independent ROB-871 gate is enabled, post-create dispatch may call
  the same fresh revalidation path for a policy-qualified order. The only
  marketable exception is §156's fresh, fee-netted `take_profit` limit sell;
  every marketable buy and every non-profit/unclassifiable sell remains carded.
- **No public submit tool.** There is deliberately no
  `order_proposal_approve` / `order_proposal_submit` MCP tool in either PR.
  A proposal reaches a broker only through the Telegram approve flow or the
  default-off ROB-871 resting-class dispatch; both reuse
  `app/services/order_proposals/revalidation.py`.
- **Accepted != filled.** A broker ACK (`record_ack`) or resting-order
  confirmation (`record_resting`) is recorded on the rung as `acked` /
  `resting` — never as a fill. The Telegram approval flow itself never writes
  `filled`/`partially_filled`; broker reconcile does so only from confirmed
  evidence through `record_fill_evidence`. Toss non-dry reconcile also repairs
  terminal ledger rows whose first proposal projection failed. See
  `revalidation.py`'s module docstring ("Principle #6").
- **Nonce replay defense.** Every Telegram button click must present the
  `approval_nonce` currently stored on the group row; `consume_approval_nonce`
  (`app/services/order_proposals/service.py`) takes a `for_update=True` row
  lock and raises `OrderProposalError("nonce_mismatch")` on a stale nonce (a
  newer message already minted a different one) or `OrderProposalError(
  "nonce_replay")` on an already-consumed nonce (a double-tap or replayed
  callback) — so neither a stale cached message nor a duplicate callback can
  ever re-trigger approval/deny. See Troubleshooting for the two error
  strings.
- **Approval-window defense in depth.** Dispatch checks `valid_until` and the
  broker/market execution session before minting a nonce or publishing a
  button. Callback handling repeats that check before nonce consumption;
  revalidation repeats it before provider preview, and a transport hook
  re-resolves it at the final KIS, Toss, or Upbit HTTP boundary for both
  submit and cancel. The evidence carries the current allowed interval end,
  so crossing the close while an awaited calendar/preview call is in flight
  also fails closed. `now >= valid_until` is expired. Missing, malformed, or
  timezone-naive validity, a missing/mismatched policy stamp, and
  unknown/stale calendar or venue evidence fail closed. US DAY proposals use
  authoritative regular-session calendars (holiday, half-day, and DST aware);
  KR preserves KRX regular and fresh, positively confirmed NXT carry; Upbit
  crypto is 24/7. Protective exits are deliberately validity-only at this
  boundary: a non-null `exit_intent` (including `loss_cut` and the
  forward-compatible `defensive_trim`) bypasses session/calendar resolution
  and approval-window policy-stamp binding at the common evaluator entry
  point. This keeps the confirmation and fresh broker guards reachable even
  when calendar evidence is unavailable. Expired, missing, malformed, or
  timezone-naive `valid_until` still fails closed, and `exit_reason` without
  `exit_intent` does not qualify.
- **Toss US extended sessions (#1116, default off).** The policy key
  `order_proposals.approval_window.toss_live_us_sessions` in
  `config/trading_policy.yaml` lists the Toss US sessions a `toss_live` /
  `equity_us` proposal may use. The default `[regular]` is the previous
  hardcoded regular-only window, with identical decisions and policy stamps.
  Adding `pre` and/or `post` (the operator's flip, by policy PR) opens them
  only for LIMIT `place` proposals (shipped `[pre, regular, post]` since
  hk 8463, 2026-12-05; the code default stays `[regular]`); MARKET, replace and cancel stay
  regular-only. Outside regular a rung with a `notional` (amount-based,
  Toss `orderAmount`), a fractional or non-positive quantity, or no limit
  price is refused as `DEFER_SESSION_CLOSED` with detail
  `toss_us_extended_session_refused:<reason>` inside
  `evaluate_approval_window_boundary`, which every production gate calls
  with the proposal rungs (dispatch, batch summary, single/batch/loss-cut
  callbacks, reconfirm, redispatch, every revalidation rung gate and the
  transport hook; a static test fails on a call without `rungs=`), always
  before any broker preview or submit (`toss_preview_order` passes these
  shapes locally even though the real order would 422 outside regular
  hours). A refused member blocks a whole batch before its nonce. Protective
  exits (`exit_intent`) keep their validity-only exemption and do no calendar
  I/O under the default key; once pre/post is enabled, a Toss US exit also
  looks up the Toss session (fail-open: an unknown calendar keeps the
  exemption), classifies it at a clock sample taken after that lookup, is
  refused the same way during pre/post, and otherwise keeps an exemption
  that ends with the current Toss session, so a session roll before the send
  re-sample fails closed. KIS US, KR and
  crypto never read the key. A pre/post decision carries
  `session_evidence.day_expiry` and a published card stores it as
  `source_asof.approval_window_day_expiry`: a pre submission's expected death
  is the following Toss regular close (Toss documentation, `measured=false`);
  a post submission's is unknown (`expected_expiry_at=null`). It is never
  derived from the KR key `order.day_expiry_kst`. Flipping the key changes
  the policy stamp, so a card published under the other value fails closed.
- **Batch nonce is not proposal authorization.** ROB-870 atomically consumes a
  separate batch nonce only after every locked member passes the approval-
  window preflight and the exact ordered `(proposal_id, nonce snapshot)`
  membership still matches the displayed batch. One missing, changed,
  expired, session-closed, or calendar-unknown member blocks the exact batch
  with zero durable batch/member nonce consumption. It then consumes each
  member's snapshotted proposal nonce through the same single-proposal
  approval path. Replaying the batch trigger cannot run the list twice.
- **Chat allowlist (authz, separate from the webhook secret).**
  `handle_callback_update` rejects any callback whose `chat.id` is not in
  `settings.order_proposals_telegram_chat_allowlist`
  (`ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR`) before doing anything else
  — distinct from the `ORDER_PROPOSALS_TELEGRAM_TOKEN` webhook secret, which
  only proves the request came from Telegram (authn), not that it came from
  an approved chat (authz).
- **Fresh broker-specific checks at every submit-capable click.** A Telegram approve does not
  submit the payload that was true at proposal-create time. KIS/Upbit rerun
  their applicable ROB-800 checks through the shared
  `_place_order_impl` dry-run preview and repeat final guards at submit. Toss
  instead calls `toss_preview_order`, never `_place_order_impl`; that preview
  supplies the normalized payload/tick plus its actual read-only warning,
  price/cost, NXT-context, and advisory sector-concentration checks. A Toss
  `loss_cut` preview also reruns the shared caller/retrospective gate
  and validates the current-price slip band. On unchanged payload,
  `toss_place_order` applies the mutation activation/confirmation gates,
  high-value check, warnings guard, opposite-pending-order guard, sell-loss
  guard, and configured NXT preflight immediately before the POST. Sell-loss
  and required mutation gates fail closed; sector concentration is advisory
  and never authorizes or blocks the send. A create-time check is never an
  approval-time bypass. See "Approval Flow" below.
- **Explicit submit identity, scoped to Telegram.**
  `ORDER_PROPOSALS_SUBMIT_AGENT_ID` defaults to the empty string. The Telegram
  approve callback trims it and temporarily binds it as caller identity only
  around proposal revalidation/submission, then restores the previous context.
  Missing or whitespace-only values bind `None`; they never inherit an outer
  request identity and a `loss_cut` submission therefore fails closed.
  Operators must set a deliberate identity and include the exact same trimmed
  value in `LOSS_CUT_ALLOWED_AGENT_IDS`. Do not add a hardcoded UUID to satisfy
  this contract.
- **Loss-cut binding scope.** `exit_intent="loss_cut"` proposals are supported
  for `kis_live|toss_live` + `equity_kr|equity_us` and `upbit` + `crypto`.
  All lanes remain limit-sell/live only. The first approve click submits
  nothing: it renders symbol/quantity/limit/current price/loss/slip band and
  retrospective evidence with a new `⚠️ 손절 확인` button. That second button
  carries a 90-second single-use nonce bound to proposal, rung, and approval
  revision. Only the second click reruns caller, retrospective-symbol/trigger,
  72-hour freshness, fresh preview, slip-band, and approval-hash checks and may
  submit. The second freshness check is intentional: a valid create can become
  stale while waiting for Telegram approval.
- **Native Toss routing and exact handoff.** `toss_live` +
  `equity_kr|equity_us` proposals route through `toss_preview_order` and
  `toss_place_order`, never the shared `_place_order_impl`. Preview supplies
  the canonical wire price/quantity, including KR tick normalization, while
  `toss_place_order` owns the fail-closed sell-loss and mutation checks directly
  before broker POST. Sector concentration from preview is advisory/soft.
  Proposal `Decimal` values cross the Toss tool boundary as exact `str | int`
  values, with no float coercion. Revalidation privately binds a stable client
  ID derived only from `proposal_id + rung` around both preview and submit,
  fails closed unless preview returns that exact ID, and privately hands the
  proposal correlation/rung into the Toss ledger. These values are not public
  MCP inputs. Submit reuses the preview's raw `approval_hash`; the proposal
  rung stores the actual `approval_hash_digest` returned by `toss_place_order`.
  For `loss_cut`, that supplied token is mandatory even when
  `TOSS_APPROVAL_HASH_MODE=off`. The Toss ledger also stores `exit_intent`,
  `retrospective_id`, and `approval_issue_id` for durable audit.
  Broker acceptance is not a fill, and any post-send ambiguity remains
  `unverified` for reconciliation rather than being retried or voided.
- **Default OFF.** `ORDER_PROPOSALS_ENABLED=false` by default
  (`app/core/config.py`). When off, the four MCP tools are not registered
  in the default profile (`registry.py`). (The 8770 TradingCodex execution
  profile that also carried them was retired by ROB-1436.)
- **Pure state machine.** `app/services/order_proposals/state_machine.py` is
  stdlib-only (no broker/DB/network imports). The DB `CheckConstraint`s only
  validate the string bag (`RUNG_STATES` / `GROUP_STATES`); the actual
  transition graph is enforced by `assert_rung_transition(...)` in the
  service layer, fail-closed via `OrderProposalInvalidStateTransition`.
- **Immutable payload + replacement lineage.** A proposal is never mutated
  in place for a price/qty change — a same-price/qty revalidation (e.g. TTL
  refresh) is a new validation revision on the same row; an actual
  price/qty change creates a new proposal row linked via
  `supersedes_proposal_id` / `superseded_by_proposal_id`, and the original is
  marked `superseded`. Its `pending_approval`/`needs_reconfirm` rungs are
  terminalized as `superseded`, `approval_nonce_used_at` is stamped, and any
  recorded Telegram approval message is edited best-effort to remove its
  buttons. Rungs already submitted, resting, or terminal are not mutated by
  lineage supersede; their broker lifecycle is handled by explicit
  replace/cancel actions.

---

## Activation

```bash
ORDER_PROPOSALS_ENABLED=true
```

Setting this env var (or config override) surfaces the four MCP tools
(`order_proposal_create`, `order_proposal_get`, `order_proposal_list`,
`order_proposal_void`) in:

- The default MCP profile (`app/mcp_server/tooling/registry.py`). The 8770
  TradingCodex execution profile was retired by ROB-1436.

With the flag off (default), none of the four tools are registered anywhere
and the tables remain unused (migration is additive and applies regardless
of the flag — `alembic upgrade head` is safe to run at any time).

Restart the MCP process after changing the flag:

```bash
uv run python -m app.mcp_server.main
```

---

## Lifecycle States

### Rung state diagram (per-rung execution lifecycle)

```
DRAFT → PENDING_APPROVAL → REVALIDATING → APPROVED → SUBMITTING → ACKED | RESTING
  → (FILLED | PARTIALLY_FILLED | CANCELLED | EXPIRED)
```

Branches:

- `REVALIDATING → NEEDS_RECONFIRM` — payload changed; requires re-approval.
- `REVALIDATING → PENDING_APPROVAL` — transient revalidation/guard failure,
  retryable, fail-closed.
- `PENDING_APPROVAL → REJECTED` — denied.
- `SUBMITTING / ACKED / RESTING → UNVERIFIED` — broker timeout/unknown.
  **Never auto-voided.**
- `PENDING_APPROVAL → VOIDED_LOCAL_STALE` — evidence-absent local staleness
  cleanup only.
- `* → SUPERSEDED` — replacement lineage (new proposal supersedes this rung's
  group).
- `* → VOIDED` — explicit void.

**Terminal rung states:** `FILLED, CANCELLED, EXPIRED, REJECTED, VOIDED,
VOIDED_LOCAL_STALE, SUPERSEDED`.

`UNVERIFIED` is a **holding** state, resolvable by later broker evidence —
never terminal, never auto-voided (occupancy + evidence-based stale cleanup
principle: a proposal only becomes `VOIDED_LOCAL_STALE` when broker evidence
is **absent**, not merely delayed or unknown).

### Group rollup (`order_proposals.lifecycle_state`)

The group-level state is a coarser rollup over all sibling rungs, recomputed
by `OrderProposalsService._recompute_group_state(rungs)` after every rung
transition (`transition_rung(...)`):

| Group state | When |
|---|---|
| `proposed` | Default; no rung has reached `approved` or later. |
| `approved` | At least one rung `approved`, none submitting/executed yet. |
| `partially_submitted` | Some rungs at/past `submitting` (acked/resting/partially_filled/filled/submitting) **and** some rungs still pre-submit (pending_approval/revalidating/approved/needs_reconfirm). |
| `submitted` | All rungs at/past `submitting`, none still pre-submit. |
| `terminal` | All rungs in a terminal state, and not fully `rejected` or fully `voided`/`voided_local_stale`. |
| `rejected` | All rungs `rejected`. |
| `voided` | All rungs `voided` or `voided_local_stale`. |
| `superseded` | Set directly when this proposal is replaced by a newer revision. |
| `expired` | *(member of the DB `GROUP_STATES` CHECK bag, but the current rollup never assigns it — see Known Item below.)* |

**Known non-blocking item:** `_recompute_group_state` never rolls an
all-`expired`-rung group up to the group-level `expired` state — an
all-`expired` rung set falls into the generic `terminal` bucket instead
(`expired` is a subset check that only special-cases `rejected` and
`voided`/`voided_local_stale`, not `expired`). This is transcribed verbatim
from the plan's own service logic and is a known item flagged for the plan
author, not a bug fixed in this PR. **Rung-level state is still correctly
recorded as `expired`** — only the group-level label is coarser than it
could be. Do not rely on `lifecycle_state='expired'` at the group level to
find all-expired proposal groups; query rung state instead (see DB
Verification below).

---

## MCP Tools

Read, create, and local void only — **no approve/submit tool exists in this PR.**

### `order_proposal_create(symbol, market, account_mode, side, order_type, proposer, rungs, thesis=None, strategy=None, rationale=None, broker_account_id=None, lot_context=None, valid_until=None, supersedes_proposal_id=None, exit_intent=None, exit_reason=None, retrospective_id=None, approval_issue_id=None)`

Persists a new proposal group + its rungs. `rungs` is a list of
`{"rung_index": int, "side": str, "quantity": str, "limit_price": str|None,
"notional": str|None}`. NOT a broker mutation. Returns
`{success, proposal_id, lifecycle_state, rungs}` on success or
`{success: false, error}` on validation failure.

For a Toss live parking symbol, the proposer first calls the read-only
`toss_proposal_accounts` tool and explicitly copies the chosen account's
canonical decimal `broker_account_id` into the top-level create argument.
The tool returns every broker-listed sequence and never chooses one, including
when several accounts exist. A strategy-lab or live-session MCP proposer must
make that choice from this broker account read for the account it intends to
trade. It must not derive the sequence from settings, rationale, a prior
proposal, or a portfolio label. The in-repo watch repricing judge can carry
the chosen value in `ProposalDraft.broker_account_id`; the proposal chain
forwards it unchanged. KR decision-table apply forwards the explicit
`action.broker_account_id` only for a Toss parking symbol; it must come from
the broker account read, and the meter rechecks it. Missing remains a created proposal with a manual
approval card, not an automatic account selection.

For the cash-sweep playbook (#883), the kr/us execution lanes additionally
expose two read-only tools: `toss_proposal_accounts` (above) and
`get_parking_exclusion` — a typed, parameter-free read of the operator-set
`user_settings.parking_exclusion` amounts to leave unparked per currency.
Only its `status=="ok"` responses authorize sweeping; `status=="unknown"`
(malformed or unreadable stored value) means park nothing — it is never a
zero exclusion. Writing the value stays operator-only via
`set_user_setting("parking_exclusion", …)` on the default profile, which is
not on the lane manifests. See `app/mcp_server/README.md` for the exact
response shape.

When proposal persistence succeeds but approval dispatch is blocked, the
success response additionally contains
`approval_dispatch={status:"blocked", code, observed_at, valid_until,
policy_stamp, session_evidence, detail}`. This is not a broker rejection:
no Telegram approval card/nonce and no broker preview/submit/cancel occurred.

If `supersedes_proposal_id` is given, the referenced proposal is marked
`superseded` and lineage (`root_proposal_id`, `supersedes_proposal_id`) is
linked on the new row. Any still-approvable rungs and approval nonce on the
old proposal are invalidated atomically. Approval/loss-cut nonce consumption
and direct revalidation independently reject superseded or terminal groups.

When `valid_until` is omitted, the service assigns the next `00:00 KST`. The
loss-cut fields `exit_intent`, `exit_reason`, `retrospective_id`, and
`approval_issue_id` are nullable. For `exit_intent="loss_cut"`, `exit_reason`
and `retrospective_id` are required; `approval_issue_id` is an optional
free-text audit note. At create
time, the retrospective must exist, belong to the same symbol, have
`trigger_type="stop_loss"` or `trigger_type="thesis_change"`, and be no more
than 72 hours old. No external issue tracker is queried. Passing this
create-time validation never authorizes a future click by itself.

### `order_proposal_get(proposal_id)`

Read-only fetch of a proposal group and its rungs by `proposal_id` (UUID).
Returns `{success: false, error: "not_found"}` if missing.

### `order_proposal_list(limit=50, symbol=None, lifecycle_state=None)`

Read-only list of recent proposal groups, optionally filtered by `symbol`
and/or group-level `lifecycle_state`. `limit` is clamped to `1..200`.

### `order_proposal_void(proposal_id, reason)`

Locally voids a proposal only when every rung is safely pre-submit. `reason`
must be non-blank and is retained as the audit reason. The tool refuses rather
than partially mutating a proposal when any rung might have an outstanding
broker state: rungs at or after submit (`submitting`, `acked`, `resting`, or
`unverified`) require broker-evidence handling instead of a local void.

### Expire versus void

- **Expire automatically:** clicking Telegram **Approve** after `valid_until`
  expires the proposal during click handling; operators do not need to issue a
  separate expiry command.
- **Void explicitly:** use `order_proposal_void` only to abandon a still
  pre-submit proposal deliberately, with a non-blank operator reason. Do not
  use it to resolve a possible broker submission; inspect/reconcile that state
  first.

---

## ROB-929 Defensive Proposal TTL Floor + Expiry Handoff

07-15 US 방어 제안 6건(GOOGL/XOM/AMZN/CRM 트림 + ORCL/AEM 매수) expired unanswered —
`valid_until` had already passed by the time anyone looked at Telegram, and the
next session rebuilt the same judgment from scratch instead of being told it
had died.

- **`exit_intent="defensive_trim"` is still rejected at create time** — code
  review caught that every submit path (`order_execution.py`,
  `orders_kis_variants.py`, `orders_toss_variants.py`) only recognizes
  `exit_intent="loss_cut"`. An earlier draft of this PR accepted
  `"defensive_trim"` at create, which would TTL-floor and list correctly but
  die in revalidation the instant it was approved — a zombie lane. That was
  reverted; `create_proposal` still fails closed with `unknown exit_intent`
  for anything but `"loss_cut"`. Execution-side support for `defensive_trim`
  is a separate, not-yet-scoped issue.
- **Approval-window TTL floor.** For `exit_intent="loss_cut"` (the only value
  `create_proposal` currently accepts), `create_proposal` raises a too-short
  `valid_until` (default or caller-supplied) up to the end of the next
  observed Telegram approval-activity window — it never shortens a longer
  caller-supplied value. Windows are defined once in
  `app/services/order_proposals/defensive_ttl.py`: US `22:30-23:30 KST` (07-15
  research); KR `08:10-09:30 KST` plus a shorter `12:00-12:15 KST` noon
  check-in (the noon window's exact width wasn't in the 07-15 record — this is
  a conservative, operator-adjustable default). Markets without a defined
  window (e.g. `crypto`) are unaffected. `DEFENSIVE_EXIT_INTENTS` also names
  `"defensive_trim"` for forward-compat with the read-only handoff tool below,
  but since create rejects it, only `loss_cut` proposals actually reach this
  floor today.
- **`order_proposal_list_expired_defensive(hours=24, market=None)`** — new
  read-only MCP tool. Lists `loss_cut`/`defensive_trim`-tagged proposals that
  expired or were voided in the last `hours` (max 720) without a human
  decision, each flagged `needs_reassessment=true`. In practice only
  `loss_cut` proposals can appear (see above); the `defensive_trim` match is
  forward-compat so this surface doesn't need another PR once execution
  support for it lands. Noise suppression: a proposal already superseded, or
  sharing a `symbol`+`side` with a still-active (non-terminal) proposal, is
  dropped — either means the decision already moved on. Reuses ROB-897's
  `updated_at`/lifecycle-state plumbing; adds no new sweep, no new
  notification path, and never mutates a broker. Wiring this into a
  session-start prompt is an orch/Hermes-side decision, out of scope here.

---

## ROB-832 Replace and Cancel Actions

`order_proposal_create` now accepts `action="place"` (the default) and
`target_broker_order_id=None` (the default). `place` keeps the existing
multi-rung contract and forbids a target. `replace` requires a target and
exactly one new-order rung. `cancel` requires a target and exactly one rung
that exactly snapshots the target's side, remaining quantity, and limit price;
it never submits a new order.

The supported target-action tuples are only `kis_live/equity_kr`,
`kis_live/equity_us`, and `upbit/crypto`. Create-time target lookup is
read-only and captures the open-order evidence. Manual or unattributed broker
orders are valid targets when that evidence matches the requested proposal.

At the Telegram click, replace re-fetches and compares the target evidence,
performs the fresh replacement preview, requests cancellation, and requires an
independent broker confirmation that the target is no longer executable before
submitting the replacement. A cancel action follows the same evidence and
confirmation path but never previews or submits a new order. A cancel failure,
timeout, mismatch, or ambiguous confirmation must therefore leave replacement
submission at zero.

### Lineage and recovery queries

```sql
SELECT
  proposal_id, action, target_broker_order_id, lifecycle_state,
  source_asof->'target_order_snapshot' AS approved_target_snapshot
FROM review.order_proposals
WHERE proposal_id = :proposal_id;

SELECT rung_index, state, broker_order_id, correlation_id, void_reason
FROM review.order_proposal_rungs
WHERE proposal_pk = (
  SELECT id FROM review.order_proposals
  WHERE proposal_id = :proposal_id
);
```

For a replacement, `target_broker_order_id` always identifies the original
order selected for cancellation. The replacement's newly accepted broker order
ID is the rung's `broker_order_id`; use its `correlation_id` with the original
target ID to reconstruct the full lineage. A cancel action retains the target
ID as its audit identity and does not create a replacement broker order.

### Replace/cancel recovery by rung state

| Rung state and outcome | Retry? | Operator action |
|---|---|---|
| `pending_approval` with `result="error"` caused by a transient target fetch failure | **Yes** | Retry the approval after broker connectivity/evidence retrieval recovers. No cancel request or replacement submit was attempted. |
| `rejected` because the fresh target snapshot mismatched the approved snapshot | **No** | Do not retry the existing proposal: the approved target is stale. Create a new proposal from a fresh target snapshot and obtain a new approval. |
| `unverified` after cancel/confirmation ambiguity | **No — not until reconciled** | Stop retries. Reconcile fresh broker evidence for the original `target_broker_order_id` and, where a replacement may have been submitted, the rung's `correlation_id` and `broker_order_id`. Take further action only after operator reconciliation establishes the broker's actual state. |

---

## DB Verification

```sql
-- A specific proposal group + its rungs
SELECT
  id, proposal_id, root_proposal_id, revision,
  supersedes_proposal_id, superseded_by_proposal_id, no_resubmit, void_reason,
  symbol, market, account_mode, side, order_type, proposer,
  lifecycle_state, valid_until,
  exit_intent, exit_reason, retrospective_id, approval_issue_id,
  validated_at, created_at, updated_at
FROM review.order_proposals
WHERE proposal_id = '<PROPOSAL_UUID>';

SELECT
  id, proposal_pk, rung_index, side, quantity, limit_price, notional,
  state, approval_hash_digest, approval_revision, idempotency_key,
  broker_order_id, correlation_id, filled_qty, void_reason,
  created_at, updated_at
FROM review.order_proposal_rungs
WHERE proposal_pk = (
  SELECT id FROM review.order_proposals WHERE proposal_id = '<PROPOSAL_UUID>'
)
ORDER BY rung_index;

-- All groups with at least one rung stuck UNVERIFIED (needs operator attention)
SELECT p.proposal_id, p.symbol, p.lifecycle_state, r.rung_index, r.state, r.broker_order_id
FROM review.order_proposals p
JOIN review.order_proposal_rungs r ON r.proposal_pk = p.id
WHERE r.state = 'unverified'
ORDER BY p.created_at DESC;

-- All-expired rung groups (group-level lifecycle_state stays 'terminal',
-- NOT 'expired' -- see Known Item above; query rung state directly)
SELECT p.proposal_id, p.symbol, p.lifecycle_state AS group_state
FROM review.order_proposals p
WHERE p.id IN (
  SELECT proposal_pk FROM review.order_proposal_rungs
  GROUP BY proposal_pk
  HAVING bool_and(state = 'expired')
);

-- Recent proposals by symbol
SELECT proposal_id, symbol, side, lifecycle_state, created_at
FROM review.order_proposals
WHERE symbol = '<SYMBOL>'
ORDER BY created_at DESC
LIMIT 50;

-- Replacement lineage for a superseded proposal
SELECT proposal_id, revision, supersedes_proposal_id, superseded_by_proposal_id, lifecycle_state
FROM review.order_proposals
WHERE root_proposal_id = (
  SELECT root_proposal_id FROM review.order_proposals WHERE proposal_id = '<PROPOSAL_UUID>'
)
ORDER BY revision;

-- A batch, its members, and per-member outcomes (nonce values remain secret)
SELECT
  b.batch_id, b.chat_id, b.window_started_at, b.window_closes_at,
  b.expires_at, b.approval_nonce_used_at, b.approved_at,
  b.approved_by_telegram_user_id, b.summary_message_id,
  p.proposal_id, p.symbol, m.approval_message_id,
  m.result, m.result_detail, m.processed_at, m.added_at
FROM review.order_proposal_approval_batches b
JOIN review.order_proposal_approval_batch_members m ON m.batch_pk = b.id
JOIN review.order_proposals p ON p.id = m.proposal_pk
WHERE b.batch_id = '<BATCH_UUID>'
ORDER BY m.added_at, m.id;
```

No SQL INSERT/UPDATE/DELETE against these tables is supported outside
`OrderProposalsService` — treat the above as read-only verification only.

---

## Telegram Approval — Activation

PR 2 adds a second, independent env gate on top of `ORDER_PROPOSALS_ENABLED`
(§ Activation above). Both must be true for a proposal to actually reach a
Telegram chat and be approvable; `ORDER_PROPOSALS_ENABLED=true` alone still
only gets you the read/create MCP tools with no approval surface.

The approval settings live in `app/core/config.py`:

| Env var | Default | Purpose |
|---|---|---|
| `ORDER_PROPOSALS_TELEGRAM_ENABLED` | `false` | Master gate. When `false`: `order_proposal_create` never dispatches an approval message (best-effort no-op — see `order_proposal_tools.py`), and `POST /trading/api/telegram/callback` returns `503 {"error": "order_proposals_telegram_disabled", ...}` without touching the DB. |
| `ORDER_PROPOSALS_AUTO_APPROVE` | `false` | Independent ROB-871 master gate. When true, eligible `limit` + `place` + no-exit-intent proposals use the fresh revalidation/submit path before human dispatch. Any policy/guard/cap/reconfirmation miss falls back to the existing approval message. Thresholds come from `config/trading_policy.yaml::order_proposals.auto_approve`; the policy version and exact decision evidence are stored in `source_asof.auto_approved`. |
| `ORDER_PROPOSALS_TELEGRAM_BOT_TOKEN` | `""` | Defined in the config schema for this feature, but **not currently read by any runtime code path** — confirmed by repo-wide grep (only referenced in the plan doc and this config declaration). The Telegram Bot API calls that actually send/edit/answer approval messages go through the existing process-wide `TradeNotifier` singleton, which is configured from the **pre-existing** `TELEGRAM_TOKEN` / `TELEGRAM_CHAT_IDS_STR` settings (`app/monitoring/trade_notifier/runtime.py::configure_trade_notifier_from_settings`) — the same bot/token already used for every other trade notification in this repo (Task 10's "reuse `TradeNotifier`, no regression" design). **Set `TELEGRAM_TOKEN` (not this variable) to the BotFather token that should actually send approval messages.** |
| `ORDER_PROPOSALS_TELEGRAM_TOKEN` | `""` | The webhook **secret token** — a value you choose, registered with Telegram via `setWebhook`'s `secret_token` param (see "Telegram Bot Setup" below). Distinct from the bot token. Gates every request under `/trading/api/telegram/` in `AuthMiddleware` (`TELEGRAM_CALLBACK_PATH_PREFIX`). |
| `ORDER_PROPOSALS_TELEGRAM_TOKEN_HEADER` | `X-Telegram-Bot-Api-Secret-Token` | The HTTP header Telegram sends the secret token back in. Telegram's own webhook mechanism hard-codes this header name — only override if you're proxying through something that renames headers. |
| `ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR` | `""` | Comma-separated Telegram chat IDs, parsed via `settings.order_proposals_telegram_chat_allowlist`. Does double duty: (1) `handle_callback_update` uses the full list as the approve/deny **authz allowlist** (any chat not in it gets `chat_not_allowed`); (2) `send_proposal_for_approval` (`dispatch.py`) sends the initial approval message to `allowlist[0]` only — the **first** entry. Empty means no chat is allowed to approve/deny and no message is ever dispatched (`dispatch.py` no-ops). This is a distinct setting from the pre-existing `TELEGRAM_CHAT_IDS_STR` (used by `TradeNotifier`'s other, non-approval notifications) — the two lists are not required to match. |
| `ORDER_PROPOSALS_TELEGRAM_NOTICES_CHAT_ID` | `""` | ROB-1052 optional second destination for **notice-class** Telegram traffic: auto-approve notices (one digest per dispatch round — the round key is the emitting batch scope in `dispatch.py::open_auto_digest_round`, i.e. one `support_reserve_net_consume` call or one `decision_table_apply` call), fill notifications, and expiry notices (the approval card itself is still edited in place; the notice is a same-text copy). Human approval cards — manual, reconfirm, batch, loss-cut confirmation — are unaffected and keep `allowlist[0]`. A separate notices chat must also appear in `ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR` or auto-veto taps from it get `chat_not_allowed`. When this and `…_THREAD_ID` are both unset, every class uses its pre-split destination exactly. |
| `ORDER_PROPOSALS_TELEGRAM_NOTICES_THREAD_ID` | unset | ROB-1052 `message_thread_id` (forum topic) applied to every notices-destination send. With no notices chat id the thread targets `allowlist[0]`, splitting by topic inside the approvals chat — callbacks then arrive from the same chat id, so no allowlist change is needed. |
| `ORDER_PROPOSALS_SUBMIT_AGENT_ID` | `""` | Caller identity temporarily bound only during Telegram approval revalidation/submission. There is no default submit identity. The operator must set a non-blank value and add the exact same trimmed identity to `LOSS_CUT_ALLOWED_AGENT_IDS`. Missing or whitespace-only input becomes no identity and keeps `loss_cut` fail-closed. Never solve this with a hardcoded UUID. |

### Resting-class automatic submission (ROB-871)

The checked-in policy seed is 3% minimum distance (`order_proposals.auto_approve.min_distance_pct`,
unchanged since ROB-871). 🔴 Per-order/daily settlement-currency caps are **not**
reproduced here — they have moved repeatedly since this section was written
(§65차/§133차 KR, §65차/§145차 US, §145차 crypto; see
`docs/runbooks/toss-auto-acceptance.md` "캡 유도와 활성화 한계" for the drift
history) and any number copied into this table goes stale again the next time
a cap moves. Read the live values from `config/trading_policy.yaml` →
`order_proposals.auto_approve.per_order_cap` / `.daily_cap` (keys `kr`/`us`/`crypto`)
or via `get_trading_policy(market=..., lane="sell")`. The env gate remains the
master switch.

Eligibility is evaluated from the fresh dry-run preview immediately before
submit: buy limit at or below `current × (1-distance)`, or sell limit at or
above `current × (1+distance)` after the existing average-cost loss guard.
Only account/market pairs with the existing target-order cancel adapter are
eligible (`kis_live` equities and `upbit` crypto); Toss and multi-rung ladders
remain human-gated so the veto and all-or-human fallback stay lossless.
Daily usage is the KST-day sum of DB rungs whose group already carries an
`auto_approved` audit; the account/day check is transaction-serialized. A
successful submit sends a summary tagged `auto:policy@<version>` with a
single-use `취소` button. Veto invokes the existing broker cancellation adapter,
re-fetches broker status, writes `source_asof.auto_approved.veto`, and edits the
message to `취소됨`, `체결됨`, or an explicit failure.
If the post-submit Telegram message cannot be delivered, dispatch immediately
uses the same cancel-and-confirm routine and records its result under
`source_asof.auto_approved.notification_failure`; it never silently leaves a
resting order without attempting compensating cancellation.

### Manual-fallback evidence (ROB-1244)

Every auto-approve demotion is retained before the ordinary approval card is
published at `source_asof.auto_approve_rejections[]`. This JSON audit is
bounded to the latest 8 attempts, 16 rungs per attempt, and 12 tag matches per
rung. Each rung carries a stable `reason_code` plus a restricted set of
decision inputs; it never carries a thesis, strategy, preview error, or other
free-text proposal payload.

The record covers both classifier rejections and the fail-closed paths that
do not invoke the classifier: a Toss verified-fill freeze, missing auto-veto
thesis, multi-rung all-or-human fallback, and an eligibility-gate exception.
For a tag rejection it stores only token, scanned field, structural path, and
character offset. The manual Telegram card shows the latest reasons (and tag
locations); `order_proposal_get` and `order_proposal_list` expose the same safe
projection as `auto_approve_rejections`.

Do not treat the audit object as proposal input. The tag scanner intentionally
excludes its own `auto_approve_rejections` key, so a second dispatch cannot
turn prior evidence into a new match or crowd out the original location.

Canary sequence: deploy with the flag off; enable only the smallest checked-in
caps and confirm one resting order plus veto; verify DB/broker convergence;
then raise caps in a reviewed policy PR. Never enable by changing both the env
gate and caps broadly in the same operational step.

### Manual batch approval (ROB-870)

The production DB source of truth for the 2026-07-13 US session is: raw 19
groups/20 rungs, minus 3/3 superseded by ROB-869, leaving 16/17 valid. The
ROB-871 counterfactual classifies 3/3 as automatic candidates, so the manual
remainder is 13 groups/14 rungs:

| Exclusive manual reason | Groups | Rungs | Operational interpretation |
|---|---:|---:|---|
| Per-order cap above the $150 US canary seed | 9 | 9 | Temporary rollout policy; expected to shrink as the reviewed cap rises. |
| Resting distance below 3% | 3 | 3 | Structurally human-gated at the current resting policy. |
| Action type (`replace` / `cancel`) | 0 | 0 | Structurally human-gated even though this session had no such rows. |
| Other: multi-rung all-or-human fallback | 1 | 2 | Structurally human-gated until atomic ladder execution exists. |
| **Total manual remainder** | **13** | **14** | |

Excluding the temporary cap leaves a structural floor of 4 groups/5 rungs in
this session. The implementation value is based on that structural manual work
(immediate/non-resting proposals, replace/cancel, multi-rung all-or-human) and
on gate-off periods where all valid proposals fall back to human approval, not
on treating the conservative $150 canary cap as permanent demand.

ROB-870 has no separate activation flag. When the existing proposal Telegram
surface is enabled, every successfully delivered, eligible manual approval
message is registered into a batch for that destination chat. The first member
opens a fixed ten-minute collection window; later members do not move the
window boundary. A summary with `전체 승인` appears at member two and is edited
as more eligible messages arrive. The batch click expires ten minutes after
the latest member, capped by the earliest non-null member `valid_until`.

Registration and click-time checks both exclude loss cuts, terminal or
superseded proposals, already auto-approved proposals, expired proposals,
used/missing proposal nonces, and groups with no pending approval rung. Loss
cuts keep their mandatory two-click evidence flow. Market orders and explicit
replace/cancel actions remain human-gated and may use the batch surface; the
batch does not weaken any action-specific fresh broker checks.

#### Health: member writer versus summary cadence (ROB-1488)

`review.order_proposal_approval_batch_members` has two timestamps and they
answer different questions:

| column | written by | what it proves |
|---|---|---|
| `added_at` | `register_approval_batch_member` (membership) | the card was published and admitted to a batch |
| `processed_at` | `record_approval_batch_member_result` (callback) | a `전체 승인` click reached that member |

An "approval digest members stopped" audit **must read `added_at`**. Reading
`processed_at` reports a healthy writer as dead, because members of
single-member windows never receive a callback result. The 2026-11-02 ROB-1488
inventory made exactly that mistake.

Two independent surfaces share the word "digest": the ROB-1052 auto-approve
digest is message-only and writes **no** row here; only the manual ROB-870
batch does. A summary requires two batch-eligible manual cards inside one
ten-minute window, so a day with two separated manual cards produces two
single-member `idle` batches and **no** summary. That is an expected idle
batch, not a lost card: the individual card was already delivered (its
`approval_message_id` is the evidence).

Read-only check (SELECT aggregates only, no writes, no Telegram call):

```bash
ENV_FILE=... uv run python -m scripts.diagnose_approval_batch_health [--json]
```

The CLI opens a READ ONLY transaction with an eight-second statement timeout.
Exit code 1 means a batch has zero members. Published cards with zero recent
members produce `status=review` and exit 0: intentional exclusions can explain
that pattern, so the aggregate alone cannot prove a stalled writer.
A non-zero `published_cards_without_member` produces `review` even when other
cards have members; inspect skip evidence for designed exclusions or registration
failures. A non-zero `frozen_unsent` also produces `review`; inspect summary
dispatch for an in-flight or stuck send. Neither observation alone proves a lost
card, and both keep exit 0. A memberless batch takes precedence as `gap`.

Every registration skip logs `order_proposals.batch_member_skipped` with a
closed category such as `loss_cut_excluded`, `proposal_terminal`,
`proposal_superseded`, `approval_window_blocked`, or `no_pending_approval_rungs`.
Dynamic reason details and superseding IDs are removed from the reason field.
Unknown reasons become `unclassified`. This adds observation only and changes
no registration, approval or callback decision.

Clicking `전체 승인` performs these steps:

1. Lock and freeze the exact ordered member/nonce-snapshot set shown by the
   batch.
2. Re-read every proposal, rerun the approval-window checks at one common
   instant, and fail the whole batch if a member is missing, changed, expired,
   session-closed, or calendar-unknown.
3. Atomically consume and commit the batch nonce only after steps 1–2 pass.
4. Process each member in its own transaction through the normal
   single-proposal nonce, approval audit, commit lease, fresh preview, guards,
   and submit path.
5. Continue after a skipped or failed member and edit each individual message
   with its own outcome.
6. Replace the summary with grouped `승인 완료`, `재확인 필요`,
   `제외/건너뜀`, and `실패` results.

The individual `✅ 승인` / `❌ 거부` messages remain available. A ROB-861
buying-power shortfall affects only that member: it receives the existing new
nonce and reconfirmation message, while later batch members continue. A
member-level unexpected error is recorded as `failed`; it does not roll back
already committed members or stop the rest of the batch.

For a deployment that will approve loss cuts, configure both sides of the
identity binding with an operator-managed identity (placeholder shown; do not
copy a real ID into this runbook):

```bash
ORDER_PROPOSALS_SUBMIT_AGENT_ID=<proposal-submit-agent-id>
LOSS_CUT_ALLOWED_AGENT_IDS=<existing-allowed-agent-ids>,<proposal-submit-agent-id>
```

### Loss-cut two-click confirmation contract (ROB-864)

The human signature is the Telegram click audit, not an external issue status.
The initial `✅ 승인` click is recorded with Telegram user, time, and consumed
nonce, but cannot submit. It edits the message to show the exact loss-cut
evidence and issues `⚠️ 손절 확인` with a new 90-second nonce. That nonce is
single-use and bound to proposal ID plus every eligible rung's index and
`approval_revision`; expiry, replay, or any binding change fails closed.

The confirmation click records its own user/time/nonce audit, then executes the
existing click-time revalidation and possible submit. `approval_issue_id` is
optional free text retained only for audit/display. It is never parsed and no
Paperclip/Linear/API lookup occurs.

Create a fresh retrospective for the execution decision. Its symbol and
trigger (`stop_loss|thesis_change`) must match, and its `created_at` must still
be within 72 hours at both proposal create and submit. Updating an older row
does not renew `created_at`; create a new correlation/row instead.

### Toss loss-cut fill polling requirement

Toss acceptance is not fill evidence, and automatic polling is default-off.
Do not enable Toss loss-cut proposals until one of these operational paths is
owned and tested:

1. Set `TOSS_FILL_POLL_ENABLED=true`, choose an operator-reviewed
   `TOSS_FILL_POLL_CRON`, deploy the worker/scheduler, and verify
   `toss_live.poll_fills_periodic` is firing during the relevant KR/US session;
   or
2. after every accepted order, run
   `toss_reconcile_orders(order_id=<broker-order-id>, dry_run=False)` and repeat
   until broker evidence is terminal.

The non-dry reconcile books only cumulative broker-confirmed deltas, projects
proposal rungs to `partially_filled|filled|cancelled`, and sweeps terminal Toss
ledger rows whose earlier proposal projection failed. `dry_run=True` is useful
for inspection but does not satisfy this convergence SLA.

Restart the process that serves both the MCP tools and the FastAPI app after
changing any of these (same restart as § Activation above).

---

## Telegram Bot Setup

1. **Create the bot.** In Telegram, message `@BotFather`, run `/newbot`,
   follow the prompts. BotFather returns a bot token — set this as the
   **pre-existing** `TELEGRAM_TOKEN` env var, not
   `ORDER_PROPOSALS_TELEGRAM_BOT_TOKEN` (see the note in "Telegram Approval
   — Activation" above: the latter is not currently read by any runtime
   code — `TradeNotifier` is configured from `TELEGRAM_TOKEN`). Never
   commit the token; place it in your operator secret store / `.env`.
2. **Find your chat ID.** Send any message to the new bot (or add it to a
   group), then call
   `https://api.telegram.org/bot<BOT_TOKEN>/getUpdates` and read
   `result[].message.chat.id`. Put that value in
   `ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR` — this is both the
   dispatch target (message goes to the first entry) and the approve/deny
   authz allowlist (comma-separate additional approver chat IDs if more
   than one person should be able to click approve/deny; only the first
   entry receives the initial message).
3. **Choose a webhook secret.** Generate a random string yourself (e.g.
   `openssl rand -hex 32`) and set it as `ORDER_PROPOSALS_TELEGRAM_TOKEN`.
   This is not issued by Telegram — you pick it and hand it to Telegram in
   the next step.
4. **Register the webhook** against your public HTTPS host:

   ```bash
   curl "https://api.telegram.org/bot<BOT_TOKEN>/setWebhook" \
     -d "url=https://<host>/trading/api/telegram/callback" \
     -d "secret_token=<ORDER_PROPOSALS_TELEGRAM_TOKEN>"
   ```

   Telegram will call this URL on every button click and echo the secret
   token back on the `X-Telegram-Bot-Api-Secret-Token` header (the default
   value of `ORDER_PROPOSALS_TELEGRAM_TOKEN_HEADER` — confirmed at
   `app/core/config.py:771`), which `AuthMiddleware` compares against
   `ORDER_PROPOSALS_TELEGRAM_TOKEN` via `hmac.compare_digest` before letting
   the request reach the router.
5. **Verify registration:**
   ```bash
   curl "https://api.telegram.org/bot<BOT_TOKEN>/getWebhookInfo"
   ```
   Confirm `url` matches your callback endpoint and `last_error_message` is
   empty.

---

## Callback Receiver — Design

**Implemented (default inline mode): webhook.**
`POST /trading/api/telegram/callback`
(`app/routers/telegram_callback.py`) is the only receiver that exists in
this repo. It:

- Is gated `503` when `ORDER_PROPOSALS_TELEGRAM_ENABLED=false` (checked in
  the router, before any DB/service work).
- Is auth-gated `403`/`401` at the middleware layer via the webhook secret
  token (see "Telegram Approval — Activation" and Troubleshooting below) —
  the router itself does no auth.
- Accepts the raw Telegram `Update` payload as a permissive `dict` (Telegram's
  schema is large/evolving; the endpoint must not reject on unknown fields).
- When `ORDER_PROPOSALS_TELEGRAM_CALLBACK_DURABLE_ENABLED=false`, delegates
  the accepted canonical callback to
  `app.services.order_proposals.telegram_callback.handle_callback_update`,
  which never raises (fail-closed webhook contract — always returns
  `200 {"ok": true}` once past the enable gate, regardless of what happened
  inside).
- Is driven purely by Telegram's own push (Telegram calls your server); there
  is **no Telegram long-polling loop or Prefect receiver flow**. In default
  inline mode no callback TaskIQ worker or recovery cron participates. This
  receiver statement does not cover broker fill reconciliation: the
  default-off Toss fill-poller TaskIQ path may later project confirmed broker
  evidence onto proposal rungs, as required by the Toss loss-cut SLA above.

**Durable inbox (W5), default-off.** The receiver above can be switched from
"run the whole workflow inline" to "commit a normalized envelope and ACK",
with a TaskIQ worker and a recovery sweep draining
`review.telegram_callback_inbox`. All three gates ship `false` and the
recovery task ships scheduleless, so nothing about this section changes until
an operator arms them in order. Durable ingress returns the same generic
sanitized `503` when the worker/recovery gates are not both armed or durable
persistence is unavailable. For accepted canonical inputs, the
post-normalization callback core and the existing Approval Flow gates below
are unchanged; R37 identifier validation may reject noncanonical input before
that core — see
`docs/runbooks/telegram-callback-durable-inbox.md` for the activation
sequence, the retry algebra (a generic `internal_error` after core entry is
**not** replayable) and the rollback ordering.

**NOT implemented — long-polling alternative (documented only, out of
scope).** `scripts/order_proposals_telegram_poller.py` is referenced in the
plan's "Out of Scope (PR 3)" section as the alternative receiver for
deployments that lack a public HTTPS endpoint (e.g. local dev behind NAT). It
does **not exist in this repo today** — do not attempt to run it, and do not
assume any polling infrastructure is present. If you need this mode, it is a
bounded follow-up PR, not a flag to flip.

---

## Approval Flow

A Telegram approve click does **not** submit "whatever was true when the
proposal was created." It re-validates from scratch, at click time, and only
submits if nothing about the world has moved since. This is deliberate:
proposals can sit unapproved for minutes-to-hours, and a stale price/qty
submitted blind would defeat the entire point of a human-approval gate.

**Step by step** (`app/services/order_proposals/telegram_callback.py` →
`app/services/order_proposals/revalidation.py`):

1. **Chat-allowlist authz.** `handle_callback_update` checks
   `chat.id` against `settings.order_proposals_telegram_chat_allowlist`
   first, before parsing anything else about the callback.
2. **Callback-data parse + proposal resolution.** `parse_callback_data`
   extracts `(action, subject_short, nonce)` from the compact
   `op:<8-char-prefix>:<nonce>` / `dn:<8-char-prefix>:<nonce>` /
   `ba:<8-char-batch-prefix>:<nonce>` string (no raw
   `approval_hash` ever appears in a Telegram message —
   `build_approval_message` explicitly redacts `payload_hash`,
   `approval_hash`, the nonce, and every rung's `approval_hash_digest` from
   the rendered text). `_resolve_proposal_id` then matches the 8-char prefix
   against `proposed`-state candidates, failing closed (no match / multiple
   matches → unresolved) rather than guessing.
3. **Expiry/session/policy-stamp gate.** Before any nonce is consumed, the
   callback requires a timezone-aware, still-future `valid_until`, re-derives
   the proposal's broker/market session capability, and compares the result
   with the mandatory dispatch policy stamp. Expiry converges through
   proposal- or rung-scoped expiry transitions without rewriting a sibling
   that already has broker evidence. A still-valid closed session returns
   `DEFER_SESSION_CLOSED` and shows the next confirmed session, without
   scheduling or automatic resubmission. Unknown/stale evidence fails closed.
4. **Nonce replay guard.** `consume_approval_nonce` takes a row lock
   (`for_update=True`) and marks the nonce used; a second click with the
   same already-consumed nonce raises `nonce_replay`, and a click after a
   fresh nonce has already been minted for a newer message (e.g. a
   `NEEDS_RECONFIRM` cycle) raises `nonce_mismatch` — see Troubleshooting
   for the distinction.
5. **Loss-cut first click.** For `exit_intent="loss_cut"`, the initial `op`
   click stops here after a fresh read-only evidence preview. It consumes and
   audits the first nonce, edits the message with order/price/loss/slip/retro
   evidence, and mints a 90-second `lc` nonce bound to proposal/rung/revision.
   It never calls `revalidate_and_submit`. A valid `lc` click consumes and
   audits the second nonce, then continues below. Non-loss-cut proposals keep
   the existing one-click flow.
6. **Commit lease.** For a normal approve or valid loss-cut confirmation,
   `acquire_commit_lease` takes a
   short-lived (`lease_seconds=10` default) in-flight lock on the group row
   — this is what prevents a double-tap on the approve button (two Telegram
   updates arriving almost simultaneously) from racing two submits. If the
   lease is already held, the second click is answered "처리 중" and does
   nothing further.
7. **Fresh dry-run preview → broker-specific checks.** Before calling a
   provider preview, `revalidate_and_submit` independently repeats the
   expiry/session/stamp gate. It then re-runs every `pending_approval` rung
   through a fresh
   `place_order_fn(dry_run=True, ...)` call. For `kis_live` equities and
   `upbit` crypto this delegates to `_place_order_impl`, which enforces the
   applicable ROB-800 guards and repeats final guards on live
   submit. For `toss_live` equities it delegates to `toss_preview_order`,
   never `_place_order_impl`; Toss preview returns the canonical wire
   `payload_preview`, including KR tick normalization, and performs only its
   read-only warning, price/cost, NXT-context, and advisory sector-concentration
   checks. For Toss `loss_cut`, it additionally runs the shared ROB-800
   authorization and loss-cut slip-band guard. After an
   unchanged comparison, `toss_place_order` runs confirmation/activation,
   high-value, warnings, opposite-pending-order, sell-loss, and configured NXT
   guards immediately before POST. Sell-loss and required mutation gates fail
   closed; sector concentration remains advisory/soft. This happens on every
   click regardless of the create-time retrospective check. A preview guard
   rejection comes back as `guard_blocked` and the rung returns to
   `pending_approval` (retryable, not terminal).
8. **Price/qty comparison against what the operator approved.** The fresh
   preview's normalized `price`/`quantity` is compared (`_norm`, which
   canonicalizes `NUMERIC(38,12)` DB values against fresh preview values so
   `Decimal("2226000.000000000000")` and `Decimal("2226000")` compare equal)
   against the rung's stored `limit_price`/`quantity`. Market-order rungs
   compare quantity only (`limit_price` is always `None` by design for
   market orders, so comparing it would always spuriously mismatch).
9. **Unchanged → submit; changed → `NEEDS_RECONFIRM`.** If the comparison
   matches, the approval-window policy is checked before entering submission
   and again by a pre-send hook immediately before the provider HTTP
   submit/cancel. Only then can a mutation leave the process. An initial
   pre-send block proves HTTP=0. A retry-time block can follow one explicit
   429/auth rejection, but never an accepted or ambiguous mutation (Upbit
   mutations are one-shot). On that proof the callback restores the
   rung/lease and, when no sibling mutation occurred, the durable proposal
   nonce to its retryable pre-click state; expiry instead converges terminally.
   The submit uses the **freshly
   minted** `approval_hash` from step 7's preview — never the one from the
   original proposal-create preview. Toss receives a privately bound client
   ID derived only from the proposal ID and rung for both preview and submit,
   so retries and date boundaries cannot change the identity; preview must
   return the exact bound ID or submission fails closed. The proposal
   correlation and rung use the same private binding and are not
   operator-controlled MCP parameters. Toss proposal numerics are converted
   at the adapter boundary to canonical `str | int` values, never floats.
   After an accepted Toss send, the proposal ledger records
   `toss_place_order`'s actual `approval_hash_digest`; it does not substitute
   the raw approval token. If the comparison does *not* match, the rung
   transitions to
   `needs_reconfirm` and a brand-new Telegram message is sent
   (`build_approval_message(..., diff=...)`) showing an explicit
   before/after, with a freshly minted `approval_nonce` — the operator must
   click again to approve the *new* numbers. **This is the load-bearing
   distinction: auto-revalidation is not the same as auto-approving a
   payload change.** The system re-checks freely; it never silently accepts
   a different price/qty on the operator's behalf.
10. **Submit outcome classification.** `_classify_submit` records `acked`
   (market orders) or `resting` (limit orders) on explicit broker success,
   `rejected` on explicit broker/guard rejection, and `unverified` — never a
   terminal state — on anything ambiguous (submit exception, unrecognized
   response shape, missing `broker_order_id`). Toss reconcile later books
   confirmed fill evidence and projects partial/fill/cancel states into the
   proposal rung. A terminal-ledger sweep retries any projection that failed
   after the row left the open scan. See Safety
   Boundaries above for why `unverified` is never auto-voided.

For a loss-cut proposal, the second-stage Telegram text shows symbol, quantity,
limit, current price, loss rate, slip band, `손절 근거`, and the retrospective
ID/lesson excerpt. An optional `approval_issue_id` is only an audit note.

**The four time concepts** (all columns on `order_proposals` /
`order_proposal_rungs`, see `app/models/order_proposals.py`):

| Concept | Column | Scope | Meaning |
|---|---|---|---|
| `valid_until` | `order_proposals.valid_until` | proposal-level | When this operator-approval *offer* stops being worth acting on at all — a proposal an operator never got to in time should not be approvable indefinitely. |
| `validated_at` | `order_proposal_rungs.validated_at` | rung-level | When this specific rung last completed a `revalidate_and_submit` pass — set by `record_ack`/`record_resting`/`record_unverified`/`mark_needs_reconfirm` in `service.py`. (`order_proposals.validated_at` exists as a group-level column in the model but is not written by any current PR-1/PR-2 code path — do not rely on it.) |
| `commit_lease_until` | `order_proposals.commit_lease_until` | proposal-level | The short (~10s) in-flight lock from `acquire_commit_lease` that stops a double-click from double-submitting — not a business-meaningful deadline, purely a mutex with a TTL. |
| *(resting deadline)* | rendered from `group.source_asof["resting_deadline"]` in `build_approval_message`'s `_build_time_lines` | proposal-level, optional | How long a resting (limit, unfilled) order is expected to stay open before it would be expected to expire/need attention — surfaced in the Telegram message when present, not a DB column of its own. |

**Server-internalized TTL (Task 13's design).** The `_place_order_impl` path
underneath `_default_place_order_fn` has its own `approval_hash` TTL (~300s,
ROB-651/ROB-653) meant to bound the time between "operator saw this exact
price/qty" and "it actually got submitted." Because `revalidate_and_submit`
mints a **brand-new** `approval_hash` from a **fresh** preview at the moment
of submission (steps 7–9 above), that hash's age at submit time is always
~0 seconds — the underlying 300s TTL is structurally never at risk of
tripping from a slow *human* round-trip (an operator taking 20 minutes to
click "approve" doesn't matter; what matters is the freshness of the preview
taken *at the click*, not the freshness of the proposal's original numbers).

---

## Live Smoke (operator-only)

**Not run in CI.** Every test in this repo's suite mocks the real
Telegram Bot API, the real broker, and every `httpx` call — see the global
ROB-816 constraint. This section is a manual, staged operator playbook
against a real Telegram bot and a real (or KIS/Kiwoom **mock**) broker
account. Never point this at a live-money account you are not prepared to
place a real (small) order through.

### Post-merge operator smoke checklist — not performed now

These are intentionally unchecked. Run them only after the PR is merged and
deployed, with the operator present and all normal live-order gates satisfied.
No test, documentation command, or pre-merge verification should perform either
live action.

- [ ] **DOT residual loss-cut canary:** approve the residual KRW-DOT stop-loss
  proposal and verify the Upbit accepted-only ledger/correlation record, then
  cancel or reconcile as planned.
- [ ] **Toss KR loss-cut canary during market hours:** create a fresh <=72h
  retrospective, then perform both Telegram clicks on a minimal KR limit-sell
  proposal. Verify the first click submits nothing, the confirmation expires
  after 90 seconds, tick normalization, the supplied
  `approval_hash`/rung handoff, exact preview `clientOrderId`, accepted-only
  Toss audit fields, and no KIS submission. Acceptance alone must not be
  reported as filled. Prove either the enabled fill-poller cadence or run
  targeted `toss_reconcile_orders(order_id=<broker-order-id>, dry_run=False)`;
  verify the proposal rung reaches partial/filled/cancelled from broker evidence.

### Preflight

1. Confirm both env gates are set in the target process's environment:
   `ORDER_PROPOSALS_ENABLED=true` and `ORDER_PROPOSALS_TELEGRAM_ENABLED=true`.
2. For a loss-cut canary, confirm `ORDER_PROPOSALS_SUBMIT_AGENT_ID` is
   explicitly non-blank and its exact trimmed value appears in
   `LOSS_CUT_ALLOWED_AGENT_IDS`. Do not rely on an implicit or hardcoded
   identity; missing/whitespace must remain fail-closed.
3. Confirm `TELEGRAM_TOKEN` (the actual bot token — not
   `ORDER_PROPOSALS_TELEGRAM_BOT_TOKEN`, which is unused), `TELEGRAM_CHAT_IDS_STR`,
   `ORDER_PROPOSALS_TELEGRAM_TOKEN`, and
   `ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR` are all set (see
   "Telegram Approval — Activation").
4. `curl .../getWebhookInfo` (see "Telegram Bot Setup" step 5) and confirm
   the registered `url` points at the target host and `last_error_message`
   is empty.
5. Restart the MCP process / FastAPI app so the new env values are loaded.

### Staged run

1. **Create a proposal** via `order_proposal_create` with a real (or mock)
   `account_mode` and a deliberately small quantity/notional — treat this
   like the first real order on a new integration, not a routine trade.
   **What to check:** the tool returns `{success: true, proposal_id, ...}`,
   and within a few seconds a Telegram message with `[✅ 승인]`/`[❌ 거부]`
   buttons arrives in the allowlisted chat, rendering symbol/market/side/
   order type/rungs/thesis/strategy/valid_until — and **no raw hash or nonce
   text visible anywhere in the message** (redaction check).
2. **Verify DB state matches the message** using the DB Verification
   queries above: `lifecycle_state='proposed'`, rung `state='pending_approval'`,
   `approval_nonce` set, `approval_nonce_used_at IS NULL`.
3. **Click Deny on a throwaway proposal first** (cheapest path to exercise
   the whole plumbing without touching a broker). **What to check:** the
   Telegram message updates to "❌ 거부됨", the rung's `state` becomes
   `rejected` in the DB, and a second click on the same (now-stale) buttons
   answers "이미 처리되었거나 유효하지 않은 요청입니다" and changes nothing
   (nonce-replay proof).
4. **Click Approve on a real small-quantity proposal** against a mock/paper
   account first (`kis_mock`, Binance Spot Demo, etc. per your broker
   preference — never start this staged run against a live account).
   **What to check:** the Telegram message updates with a per-rung result
   summary (e.g. "체결 대기(접수)" / "주문 유지(대기)"), the rung transitions
   through `revalidating → approved → submitting → acked|resting` in the DB,
   `broker_order_id` and `correlation_id` are populated, and (for a market
   order) `record_ack` fired / (for a limit order) `record_resting` fired —
   confirm via the DB Verification query, not just the Telegram text.
5. **Force a `NEEDS_RECONFIRM` cycle deliberately**: create a limit-order
   proposal, then before approving, move the market away from the limit
   price enough that a fresh preview would price it differently (or just
   wait through a volatile few minutes on a liquid symbol). Click Approve.
   **What to check:** a **new** Telegram message arrives with "재확인 필요"
   framing and an explicit before/after diff, the original message is
   edited to "⚠️ 재확인 필요...", the rung is `needs_reconfirm` in the DB,
   and a fresh `approval_nonce` was minted (different from the original).
6. **Only after 3–5 clean cycles on mock/paper**, repeat step 4 once against
   a real live account with the smallest possible size, with a human
   watching the whole way through — this is the actual bar for calling PR 2
   "live-verified," not just "code review passed."
7. **Confirm `UNVERIFIED` handling** by killing network connectivity (or
   otherwise forcing a submit-phase exception) mid-approve on a mock/paper
   proposal, if your test environment supports it. **What to check:** the
   rung lands in `unverified` (never a terminal state). Broker reconcile can
   later establish what happened in the broker ledger, but this branch does
   not automatically converge the proposal rung; that wiring is PR 3c / #1498.
   See Troubleshooting.

Record the `proposal_id` and DB query output for every step you run (see
"Evidence Template" below) so results are auditable, not just "it worked."

---

## Evidence Template

Paste this block (filled in) when reporting an issue with the Telegram
approval flow. Every field maps to a real, queryable column — pull the
values from the DB Verification queries above (`review.order_proposals` /
`review.order_proposal_rungs`), not from memory or the Telegram message
text alone.

```
proposal_id:            <review.order_proposals.proposal_id>
symbol / market:        <symbol> / <market>
rung_index:             <order_proposal_rungs.rung_index>

Timestamps:
  created_at:            <order_proposals.created_at>
  validated_at (rung):   <order_proposal_rungs.validated_at>
  approved_at:           <order_proposals.approved_at>

States:
  rung state:             <order_proposal_rungs.state>
  group lifecycle_state:  <order_proposals.lifecycle_state>

Telegram chat_id:        <redact last digits if sharing outside the team>

Broker evidence:
  broker_order_id:       <order_proposal_rungs.broker_order_id>
  correlation_id:        <order_proposal_rungs.correlation_id>
  approval_hash_digest:  <order_proposal_rungs.approval_hash_digest>
  idempotency_key:       <order_proposal_rungs.idempotency_key>

What happened (free text):
  <expected vs. actual behavior, exact Telegram button clicked, any
   error text shown by Telegram (e.g. "이미 처리되었거나 유효하지 않은
   요청입니다"), and whether this is reproducible>
```

---

## Troubleshooting

### MCP tools not visible

Confirm `ORDER_PROPOSALS_ENABLED=true` is set in the MCP process environment
(not just the shell you're running a script from), then restart:

```bash
uv run python -m app.mcp_server.main
```

Check the default profile (`registry.py`); the 8770 TradingCodex execution
profile was retired by ROB-1436.

### `order_proposal_create` returns `{success: false, error: ...}`

The error string comes from either a `ValueError` (bad decimal in a rung
quantity/price/notional, malformed `valid_until` ISO timestamp, malformed
`supersedes_proposal_id` UUID) or an `OrderProposalError` subclass raised by
the service (e.g. an invalid rung transition, unknown market/account_mode/side
value rejected by the DB `CheckConstraint`). Fix the input and retry — no
partial row is left behind (the session is not committed on the exception
path).

### `OrderProposalInvalidStateTransition`

Raised by `assert_rung_transition` when a rung is asked to move to a state
not in its allowed-next set (see the state diagram above). This should never
surface from the PR 1 read/create MCP tools (`order_proposal_create`/`get`/
`list` never drive a transition). It is exercised directly by
`tests/services/order_proposals/test_state_machine.py`, and in normal
operation by the PR 2 Telegram approval flow's internal callers
(`app/services/order_proposals/telegram_callback.py`,
`app/services/order_proposals/revalidation.py`) via the service's
`transition_rung`. If you see it surface from a live Telegram click, it
means the click-time code attempted a transition the state machine
considers illegal from the rung's current state — treat it as a bug report,
not routine operator error.

### A proposal I expect to be `expired` at the group level shows `terminal`

Expected — see the Known Item in Lifecycle States above. Check rung-level
`state = 'expired'` directly; the group rollup does not (yet) special-case
an all-expired rung set.

### Migration state

```bash
uv run alembic current
uv run alembic heads
```

The ROB-816 migration (`20260710_rob816_order_proposals`) is additive-only
(two new tables, no existing table changes) and chains off
`20260710_rob800_exit_intent`. `downgrade()` drops indexes then tables in
reverse order and is safe in non-production environments.

ROB-870 adds the equally additive
`20260714_rob870_approval_batches` head with
`review.order_proposal_approval_batches` and
`review.order_proposal_approval_batch_members`. Apply it before enabling the
updated runtime; its downgrade drops the member table before the batch table.

### `403 Telegram callback token not configured`

`AuthMiddleware` returns this when `ORDER_PROPOSALS_TELEGRAM_TOKEN` is unset
or empty on the process serving `/trading/api/telegram/*` — the webhook
secret must be set fail-closed rather than accepted with a blank/missing
value. Set `ORDER_PROPOSALS_TELEGRAM_TOKEN` (see "Telegram Approval —
Activation") and restart. (The middleware also returns this same 403 shape,
with a different detail string, if `ORDER_PROPOSALS_TELEGRAM_TOKEN_HEADER`
is set to an empty string — don't blank that setting out.)

### `401 Invalid Telegram callback token`

`AuthMiddleware` returns this when the value in the
`X-Telegram-Bot-Api-Secret-Token` header (or whatever
`ORDER_PROPOSALS_TELEGRAM_TOKEN_HEADER` is set to) does not match
`ORDER_PROPOSALS_TELEGRAM_TOKEN` (compared via `hmac.compare_digest`).
Usually means the webhook was registered with a different secret than the
one currently configured — re-run `setWebhook` with the current
`ORDER_PROPOSALS_TELEGRAM_TOKEN` value (see "Telegram Bot Setup" step 4), or
check `getWebhookInfo` for a stale registration.

### `chat_not_allowed`

`handle_callback_update` returned `{"handled": false, "reason": "chat_not_allowed"}`
because the callback's `chat.id` is not in
`settings.order_proposals_telegram_chat_allowlist`. Add the chat ID to
`ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR` (see "Telegram Bot Setup" step
2 for how to find it) and restart. This is an authz failure, not an authn
failure — the webhook secret token check already passed by the time this
fires.

### `nonce_mismatch`

`consume_approval_nonce` raised `OrderProposalError("nonce_mismatch")` — the
`nonce` embedded in the clicked button's callback data does not equal the
row's *current* `order_proposals.approval_nonce` value. Expected and correct
when clicking a button on a Telegram message that has since been superseded
by a fresh message minting a new nonce — either a `NEEDS_RECONFIRM` resend
(`telegram_callback.py`'s reconfirm branch) or a brand-new
`send_proposal_for_approval` dispatch (`dispatch.py`) for the same proposal.
The old message's buttons are stale by design; approve/deny only the most
recent message for a given proposal.

### `proposal_superseded_by:<proposal_id>`

The clicked proposal was replaced by the named proposal. The old group's
approvable rungs and nonce were invalidated when the replacement was created,
and neither approval nor direct revalidation can submit it. Use the newest
proposal's Telegram message; if the old message edit failed, its visible
buttons are stale but server-side guards remain authoritative.

### `nonce_replay`

`consume_approval_nonce` raised `OrderProposalError("nonce_replay")` — the
clicked nonce *does* match `order_proposals.approval_nonce`, but
`approval_nonce_used_at` is already set (that nonce was already consumed).
Expected and correct in two cases: (1) a genuine double-tap/duplicate
Telegram update delivery for the same click, (2) clicking an already-
approved/denied proposal's message again (approve/deny does not mint a new
nonce on that message, so its buttons remain clickable but inert). If
neither explains it, check whether something outside the Telegram flow
called `set_approval_nonce`/`consume_approval_nonce` directly (should never
happen outside `dispatch.py`/`telegram_callback.py`).

### `approval_batch_nonce_replay` / `approval_batch_expired`

`approval_batch_nonce_replay` means the `전체 승인` trigger was already
consumed. The original execution may still be processing or may already have
finished; inspect the summary and the batch DB query above instead of clicking
again. `approval_batch_expired` means its click TTL or a member's earlier
`valid_until` boundary passed. Use the still-current individual messages, or
create/dispatch fresh proposals where their individual approval window also
expired. `approval_batch_not_found` means the compact batch prefix resolves to
no unique durable batch; fail closed and use individual approvals.

### Batch summary contains `제외/건너뜀` or `실패`

`제외/건너뜀` is an expected click-time race outcome: the member became
terminal/superseded/auto-approved/expired, its proposal nonce was already used,
or it no longer has a pending approval rung. `실패` is an isolated unexpected
member error. Later members still run in both cases. Check the individual
message, `result_detail` in the batch DB query, and the proposal/rung state;
retry only through a current individual approval button or a newly dispatched
proposal. Never replay the batch callback.

### `NEEDS_RECONFIRM` loop (a rung keeps coming back needs_reconfirm)

Each `NEEDS_RECONFIRM` cycle mints a fresh nonce and re-sends the message —
a rung that needs reconfirmation on every approve attempt usually means the
symbol is fast-moving or thin/illiquid enough that the price at click time
never matches the price at the *original* proposal-create time (or the
previous reconfirm's numbers). This is the guard chain working as intended,
not a bug. Options: widen the operator's price tolerance before creating the
next proposal revision, act manually through the normal order tools instead
of via a proposal for that specific symbol, or accept the latest diff and
click Approve again promptly (before the price moves further).

### `UNVERIFIED` rung — never auto-voided

A rung in `unverified` state means `revalidate_and_submit` could not
classify the broker's response after a real submit attempt (network
exception, ambiguous status, missing `broker_order_id` — see
`revalidation.py`'s `_classify_submit`). By design this is a **holding**
state, not terminal, and nothing in this feature auto-voids it. To investigate,
run the existing broker-evidence reconcile tools —
`kis_live_reconcile_orders` (KR) or `live_reconcile_orders` (US/crypto,
see `docs/runbooks/kis-live-order-reconcile.md` /
`docs/runbooks/live-order-reconcile.md`) — against the rung's
`correlation_id`/`broker_order_id` (from the DB Verification query or the
Evidence Template above) to pull real order-status evidence and determine
whether it actually got submitted, filled, or rejected. For Toss use targeted
`toss_reconcile_orders(order_id=<broker-order-id>, dry_run=False)`; it projects
confirmed partial/fill/cancel evidence through `record_fill_evidence` and
retries terminal-row projection drift. Pending/unknown evidence never infers a
terminal proposal state.

## 보드 승인 채널 (hk 8469)

- 제안을 보드에서 승인하려면 생성 시 `approval_channel="board"` 를 주거나 `ORDER_PROPOSALS_DEFAULT_APPROVAL_CHANNEL=board` 로 기본값을 바꾼다. `board` 제안은 Telegram 카드 없이 승인 바인딩만 게시된다.
- 보드 라우트 `/trading/api/order-approvals/` 는 `ORDER_APPROVAL_BOARD_ENABLED=true`, 다른 토큰과 다른 `ORDER_APPROVAL_BOARD_TOKEN`, `ORDER_APPROVAL_OPERATOR_EMAILS` 가 모두 있어야 열린다(기본 off, 켜기는 운영자). 요청 헤더는 `X-Order-Approval-Token` 과 `X-Operator-Email` 하나.
- 보드는 `place` 제안만 표시·처리한다(기존 `action=NULL` 포함). cancel·replace는 목록과 상세에서 보이지 않으며 승인·거부·손절 확인 POST는 409 `board_action_unsupported`로 거부한다. Telegram의 cancel·replace 처리는 그대로이며, 대상 주문 스냅샷을 검토하는 보드 지원은 hk 8489 후속이다.
- 승인 흐름: `GET /pending` → 행의 `nonce`·`approval_hash` 를 `POST /{id}/approve|deny` 본문에 그대로 보낸다. 손절은 `approve` 응답의 `confirmation_token` 을 받고, `GET /{id}` 로 새 `nonce`·`approval_hash` 를 읽어 `POST /{id}/loss-cut-confirm` 을 보낸다. 409 `nonce_used`/`binding_stale` 은 다시 GET 해서 현재 바인딩을 확인한다.
- 승인 주체 기록: `approved_by_subject = board:<email>`.

## 보드 주문 요청 (hk 8471)

- 켜기(운영자): 마이그레이션 `20261205_hk8471_order_requests` 적용 → `ORDER_REQUESTS_ENABLED=true`. 인증은 보드 승인과 같은 `ORDER_APPROVAL_BOARD_TOKEN`·`ORDER_APPROVAL_OPERATOR_EMAILS`. 실계좌 요청은 추가로 `ORDER_APPROVAL_BOARD_ENABLED=true` 와 `ORDER_PROPOSALS_ENABLED=true` 가 필요하다. 기본은 모두 꺼짐.
- 미리보기: `GET /trading/api/order-requests/preview?plan_id=<id>&account=<계좌>` — 주문안, 예상 비용(추정), 저장 시세와 수신 시각, 계좌별 거절 사유를 본다. 아무것도 만들지 않는다.
- 만들기: `POST /trading/api/order-requests` 본문 `{"plan_id": <id>, "account": "<계좌>", "request_id": "<요청 식별자>"}`. `request_id` 는 의도 하나에 하나만 만든다. 응답을 못 받았으면 같은 `request_id` 로 다시 보내면 저장된 결과가 돌아온다.
- `outcome` 별 조치:
  - `pending_operator_approval`: 보드 승인 대기함(`/trading/api/order-approvals/pending`)에서 승인하거나 거절한다.
  - `not_published`: 제안은 저장됐지만 게시되지 않았다(`detail.code`, 예: 장 마감). 세션 안에서 `order_proposal_redispatch`(dry_run 먼저, 현재 `ORDER_PROPOSALS_TELEGRAM_ENABLED` 필요)로 다시 게시하거나 `order_proposal_void` 한다.
  - `accepted`: 모의 접수. 체결은 아니다. 해당 모의 계좌의 대사 절차로 확인한다.
  - `rejected`: 보내지 않았거나 브로커가 거절했다(`detail`).
  - `uncertain`·`unresolved`: 다시 보내지 말고 해당 계좌의 주문 조회·대사로 `mock_ref`/`correlation_id` 를 확인한다.
- 409 `plan_mock_only`: 실계좌로 쓰려면 워치리스트에 종목(예산 포함)을 추가한다. 다음 플랜부터 실계좌가 가능하다(US 는 계획 전략이 레지스트리에서 `live` 여야 한다).
