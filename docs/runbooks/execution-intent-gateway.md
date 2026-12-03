# Execution intent gateway route: enabling it and the operator-present mock run (ROB-1461)

This runbook covers the HTTP route between the fillwire E2 executor and the E1 intent gateway, for the KIS mock account only. It has the steps to enable the route, run one mock order with an operator present, stop, and roll back.

The contract is in `docs/design/1440-intent-gateway-contract.md`. fillwire's half of the run is in fillwire `docs/e3a-mock-runbook.md`.

The route is off by default. Merging the code enables nothing, and no scheduler or service unit starts it.

## Before you schedule a run

Every item must hold. Code availability alone does not satisfy the operator steps. Rows 5–8
belong to the coordinated evidence route (`docs/contracts/rob-1263-kis-coordination-adapter.md`),
which an ordinary mock submit does not use since hk 3741; they apply only if the operator
installs that route.

| # | Precondition | Owner | State |
|---|---|---|---|
| 1 | ~~A KR mock coordination route is installed.~~ **Not a precondition since hk 3741** (`decision/2026-11-09/kis-mock-like-live`): a general KR mock place/cancel does not use the coordinated route or the writer lease. It reserves its `idempotency_key` in the `kis_mock` scope before sending and, if the send result is unclear, keeps the reservation and never resends | — | Not required |
| 2 | fillwire has a live book feed and ledger fills, its `execmock` send-mode refusal is removed, and its `Query` calls the [query endpoint](#what-the-route-serves) | fillwire PR | **Not done** |
| 3 | The ROB-1440 migration `20261101_rob1440_intent_gw` is applied | Operator | Check with `uv run alembic current` |
| 4 | One intent is stored through `SqlAlchemyGatewayStore.store_intent`: `account = "kis_mock"`, 1 share, `max_notional_krw` below 100,000, expiry within 30 minutes | Operator | Per run |
| 5 | The ROB-1263 evidence migration `20261102_rob1263_kis_evidence` is applied; new tables and append-only triggers exist | Operator only | Pending operator verification; builders do not apply migrations |
| 6 | `KIS_MOCK_PHYSICAL_ACCOUNT_FINGERPRINT` is set on the one mock route process; derive it using `kis_mock_account_fingerprint` from the approved mock credential namespace, without printing credentials or account numbers | Operator only | Unset remains UNKNOWN/BLOCKED |
| 7 | Required for this run: `KIS_MOCK_E3_ACTIVATION_ENABLED=true` supplies the approved single-run E3 bindings from contract §6, with a matching mock fingerprint | Operator on the one foreground process only | Default off/BLOCKED; opt-in gives registry readiness, not permission to skip any other precondition |
| 8 | A reviewed exact-account position-proof source establishes `account_position_reconciled` for recovery (hk 2690) | Separate implementation and review | **Not available; do not install the route** |

The approved installer must call
`kis_mock_registry_from_environment()` to obtain the effective registry, construct
`KISMockEvidenceStore(session_factory, entry=effective_kr_mock_entry)`, and use
`store.ports()` in the coordinated route. This changes only the KR mock binding.
Keep the route uninstalled until rows 5–8 are verified. Identity alone is an
identity pin; the separate exact activation opt-in supplies the approved bounded
policy/cap/owner/canary labels. The canonical registry remains default off. No
recovery scheduler or automatic replay is installed. The designated manual KIS
mock reconciler now reads exact attributed ODNOs and records native evidence,
but it cannot establish account-position reconciliation. Even a confirmed full
fill stays held. The position-proof work in hk 2690 and its review are required
before route installation; neither elapsed time nor a local ledger state releases
a claim.

The activation opt-in is required for this E3 run and remains default off.
Its contract is configuration only: exactly 1 share per intent, `max_notional_krw < 100000`, expiry at most 30 minutes after authorization,
at most 1 working order per intent, and one intent for this E3 run. The owner is
the E1 gateway route and the writer is gateway; the operator stays present while
the process runs in the foreground. The canary is the single run below. Store
the E1 intent with these bounds before starting: registry readiness does not
rewrite a broader stored intent. Existing E1 intent caps and journal decisions
remain the enforcement path. Removing the setting returns the effective KR mock
row to canonical defaults (plus any still-configured fingerprint), BLOCKED
with writer/auto false and E3 policy/cap/owner/canary bindings removed; no
recurrence is authorized.

Since hk 3741 the route places a KR mock order without the coordination route, provided the intent, the gates and the kill switch allow it. Use a first run with one share to check the wiring.

## Inspect surviving dispatch claims

Use the existing `kis_mock_reconciliation_run` MCP tool without market, symbol,
or ledger-id filters. It first performs its existing holdings reconciliation;
the additional `dispatch_recovery` result covers this physical account's
surviving dispatch claims. The mock configuration and fingerprint must be
available and match the actual mock client. The default `dry_run=True` makes no
evidence writes. A holdings-only `dry_run=False, confirm=True` also leaves the
append-only dispatch evidence unchanged. To permanently record eligible native
readback, explicitly add `record_dispatch_evidence=True` to that confirmed,
unscoped call. This separate flag defaults to false; using it with a preview or
scope filter is refused before the holdings reconciliation starts.
No order submission, cancel, retry, or claim release is performed by recovery.

Each discovered claim has its exact `claim_id`, `status="retained"`, and
`reason="position proof unavailable"`. `readback` distinguishes exact full
fill, accepted or partial status, and uncertainty. Missing/blank ODNO does not
trigger a broker read; an order-number mismatch, ambiguous result or failed read
remains uncertain. The query is restricted to the claim's KST day, bracketed by
its matching post-send ACK. If the timestamps span days, or the broker returns
zero or multiple rows for that day, the claim remains uncertain. Rows from a
later day are ignored. A terminal event explicitly records position proof as false;
repeating the same readback does not add a second event. The account remains
blocked while any claim survives. If identity or claim discovery is unavailable,
the result is uncertain and does not pretend to enumerate claim IDs.

## What the route serves

| Request | Purpose |
|---|---|
| `POST /execution-intents/children` | One child request: submit, amend or cancel |
| `GET /execution-intents/children/<idempotency_key>` | One recorded child |
| `GET /execution-intents/intents/<intent_id>` | The intent's children and the reconcile view |
| `GET /execution-intents/intents/<intent_id>/fills` | Committed, effective ledger fills for journaled order IDs; no account numbers |

## Settings

| Name | Default | Effect |
|---|---|---|
| `EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED` | `false` | Off: every path answers 404 before any DB access |
| `EXECUTION_INTENT_GATEWAY_TOKEN` | empty | Empty: every request answers 403. Wrong or missing token: 401 |
| `EXECUTION_INTENT_GATEWAY_TOKEN_HEADER` | `X-Execution-Intent-Gateway-Token` | Must match fillwire's `token_header` |
| `KIS_MOCK_PHYSICAL_ACCOUNT_FINGERPRINT` | empty | Optional §4 fingerprint only; unset blocks identity and opt-in activation, set alone does not enable orders |
| `KIS_MOCK_E3_ACTIVATION_ENABLED` | `false` | Only exact `true` plus matching mock identity supplies the approved §6 single-run bindings; no host env change is made by this PR |
| `EXECUTION_INTENT_GATEWAY_ENABLED` | unset | The E1 gate. Anything except exactly `true` means E1 answers `gateway_disabled`. It is read from the process environment, not from an env file |

Put these on the one container or process that serves the route. Do not add them to a shared env file such as `.env.api`. If the operator elects
the bounded E3 activation, pass `KIS_MOCK_E3_ACTIVATION_ENABLED` and the
fingerprint only to that one process; neither is enabled by the start command
below or by merging this code.

## Enable the route

1. Generate a token and put it in the operator secret store. Do not commit it, and do not print it in a shared terminal.

   ```sh
   openssl rand -hex 32
   ```

2. Check that the kill switch reads `ACTIVE`:

   ```sql
   SELECT mode, reason, updated_by, updated_at FROM review.kis_mock_runner_control WHERE id = 1;
   ```

3. Start the route in the foreground on the host where fillwire runs. Set `image` to the digest of the deployed version and `env_file` to the shared env file, as in the retired H5 playbook (hk 6457). Export the token in your shell first, so that its value is not on the command line.

   ```sh
   docker run --rm --network host --env-file "$env_file" \
     -e EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED=true \
     -e EXECUTION_INTENT_GATEWAY_ENABLED=true \
     -e EXECUTION_INTENT_GATEWAY_TOKEN \
     "$image" \
     /app/.venv/bin/python -m scripts.run_execution_intent_gateway --port 8782
   ```

   Do not add `-d` or `--restart`. The process stays up only while an operator is watching it. The server exits 2 for any host that is not a numeric loopback address, including the name `localhost`.

4. Check the gates from the same host. The first answer must be 401. The second must be 200 with `"status":"refused"` and `"reason":"confirm_required"`. Neither one creates a journal row.

   ```sh
   URL=http://127.0.0.1:8782/execution-intents/children
   BODY='{"action":"submit","intent_id":"00000000-0000-4000-8000-000000000000","idempotency_key":"gate-check-0001","quantity":1,"limit_price_krw":1}'
   curl -s -w ' [%{http_code}]\n' -X POST "$URL" -H 'Content-Type: application/json' -d "$BODY"
   curl -s -w ' [%{http_code}]\n' -X POST "$URL" -H 'Content-Type: application/json' \
     -H "X-Execution-Intent-Gateway-Token: $EXECUTION_INTENT_GATEWAY_TOKEN" -d "$BODY"
   ```

## Run one mock order

Do this only when every precondition holds. The operator stays present for the whole run.

1. Store the intent (precondition 4), and note its `intent_id`.
2. Read the intent. Expect `"reconciled":true`, `"view":{"filled_qty":0}` and no children.

   ```sh
   curl -s -H "X-Execution-Intent-Gateway-Token: $EXECUTION_INTENT_GATEWAY_TOKEN" \
     http://127.0.0.1:8782/execution-intents/intents/<intent_id>
   ```

3. Follow fillwire `docs/e3a-mock-runbook.md`, "Run steps": dry run first, then send with `url = "http://127.0.0.1:8782/execution-intents/children"`.
4. Watch these until the intent finishes or a stop condition fires:
   - **Executor journal:** every `send` is followed by an `outcome`, and no key repeats.
   - **E1 rows:** `SELECT idempotency_key, action, state, refusal_reason, broker_order_id FROM review.execution_child_requests WHERE intent_id = '<intent_id>' ORDER BY id;`. Each state must match the executor journal.
   - **Ledger:** every fill the executor counts has a ledger row whose order id is in the journal.
   - **KIS mock HTS:** at most one working order for the intent, and its price is within the intent's bound.

## Stop conditions

Stop on any of these. Set the kill switch, then stop the process.

| Condition | Why |
|---|---|
| An outcome is `conflict` | The executor reused a key with a different body. That is a bug |
| An outcome is `uncertain` or `sending`, and the query keeps answering `view: null` | The order may exist, and there is no evidence to say. Clear it at the broker |
| A `result` carries a `followup_*` `reason_code` | The capability was refused, so the binding between journal and ledger is broken. Zero broker calls were made for that child |
| A `refused` outcome other than `submissions_killed` or `authorization_expired` | E2 sent something E1 forbids, so the mirror or the binding is wrong |
| The query keeps answering `fill_evidence_conflict` or `order_identity_ambiguous` | The ledgers disagree about this order, and more waiting may not settle it. Check the order at the broker. E1 may refuse the cancel, and `view` stays `null` even after you clear the order, so abandon the intent |
| A second working order for the intent appears at the broker | E2 tracks one order |
| A fill has no ledger row, or a ledger row names an unknown order id | Fill attribution is broken |
| Any answer other than 200 repeats | The route or the DB is unhealthy, and E2 reads each one as an unknown outcome |

To set the kill switch, use the existing control service (`PostgresKillSwitchStore.set_mode`). Do not edit the row by hand. `GLOBAL_FREEZE` refuses submit and amend. A cancel is still allowed.

## After a stop

1. Cancel the working order through E1 if the journal allows it. A cancel needs no `ACTIVE` kill state. It is refused with `target_superseded` if a later child has an unknown outcome, and it ends `uncertain` with `followup_remainder_unknown` if the order ledger shows no remainder.
2. If E1 refuses the cancel, clear the order at the broker (KIS mock HTS), and record that you did.
3. Do not edit journal rows. DB triggers refuse it, and an unknown row stays on the record.
4. Attach the executor journal, the E1 rows and the query answer to the ticket.

## Roll back

1. Stop the process. The route is gone, because nothing else serves it. Stored intents expire on their own.
2. If you only want to disable it, restart without `EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED=true`, and every path answers 404.
3. Remove the token from the secret store.
4. Keep the journal. The downgrade of the ROB-1440 migration refuses while rows exist, because a forgotten key could send again. The ROB-1263 evidence migration also refuses downgrade while evidence exists. Keep its append-only records; stopping the route requires no database rollback.

A reverted build keeps one data effect. An amend that already ran re-pointed its `kis_mock_order_ledger.order_no` at the replacement number, and the previous number stays in `last_reconcile_detail.modified_from_order_no`. Leave those rows as they are.

## Limits

- **`view` is not broker truth.** It comes from the journal and the ledger, and the route calls no broker. An order placed outside the gateway does not appear.
- **`filled_qty` is only as complete as `execution_ledger`.** It sums fills on the intent's orders, by number and KST trading day, because KIS order numbers repeat across days. A fill that has not reached `execution_ledger`, or that is stamped on another day, is not counted. If the row later records a confirmed cancel, nothing shows the missing fill, and `view` understates it. Check the KIS mock HTS before you size a new intent from `view`.
- **An order closes only on execution-ledger fills under its own number.** The order ledger's `attributed_fill_qty` cannot prove it: it shares out the whole symbol's holdings change, so another order's fill can appear on a resting order. If that estimate exceeds the execution ledger, the query answers `fill_evidence_conflict` and `view: null`. A lagging feed clears this when it catches up. If the fill belongs to another order, it never clears (see [Stop conditions](#stop-conditions)).
- **Run one fill writer for mock.** If both fillwire and the in-app monitor write mock fills, one fill can land twice, and a doubled total can close a live order. Nothing detects this below the order's quantity. `kis_ws_is_mock` and `EXECUTION_LEDGER_COMMIT_ENABLED` both default to off. Keep the in-app monitor off for mock while fillwire writes.
- **The fill feed must exclude accept notices.** Quarantine refuses mock rows, so a `CNTG_YN=1` phantom in a mock feed cannot be excluded later and can close a live order. Confirm that the deployed fillwire has the #1172 decoder fix before the run.
- **A cancel after a partial fill sends the ledger's order quantity.** The capability checks the remainder, but the existing cancel path sends the full quantity to KIS. The first mock run should check how KIS answers this.
- **A refused or contended follow-up strands the order in the journal.** If the mint is refused, or another writer holds the KIS mock lease, the child ends `uncertain` with zero broker calls. E1 cannot tell that apart from a send that may have happened, so later cancels of that order answer `target_superseded`. Clear the order at the broker. `result.reason_code` or `result.error_class` on the child says which case it was.
- **The kill state is read once, at reservation.** A send can still cross a newly engaged kill in the time between the journal commit and the wire (design doc, "Expiry and kill at the wire").

## KIS US day-market shadow account (hk 7456)

The `kis_live_us_day` account accepts v4 shadow intents for the `kis_us_day`
venue. A trusted Python issuer registers a `KisUsDayMandate` and then an
`ExecutionIntentV4` through `KisUsDayShadowPath.store_mandate` and
`store_intent`. Both must bind to the same KIS US sleeve in state `shadow`.
A mandate sets allowed symbols, total simulated USD-cent budget, a price band
in basis points and an expiry. Each intent binds one symbol, side, USD-cent
limit and its own quantity and notional caps.

Submit through `POST /execution-intents/children` with `action="submit"`,
`intent_id`, `idempotency_key`, integer `quantity` and integer
`limit_price_usd_cents`. The usual route, token, gateway and confirmation
gates apply. The P6 calendar determines the valid shadow window.
Read the result through
`GET /execution-intents/shadow/kis-us-day/children/{idempotency_key}`.
A successful result has `status="shadowed"` and `sent=false`. Each simulated
submit consumes the intent and mandate caps for their lifetime. Replaying the
same key returns the stored result.

The account control row starts at `GLOBAL_FREEZE`. Changing it or setting an
environment variable cannot arm the account. Live promotion requires a
separate decision covering the P6 caps, USD-to-KRW budget authority, cancellation
ownership before market close, and expiry.

## Level plan intents and the dry replay (hk 8004)

A `public.level_plans` version row (account type `mock`, KRX, `krx_regular`, a buy)
becomes one immutable v3 intent bound to its scoring run, batch, plan row and plan
version. The rules, refusal codes and the order-status read before any cancel are
in `docs/agent-contracts/broker-and-ledger-contracts.md` (the hk 8004 section).

- **Issued through the loopback route (hk 8214), not by a scheduler.**
  `issue_level_plan_intent` is called by `POST /execution-intents/level-plans/{plan_id}/versions/{version}/intents`
  (next section); nothing schedules it. Applying `20261202_hk8004_level_intent` is an
  operator step and changes no behaviour by itself.
- **Dry replay** (no database, no broker, no environment change):

  ```bash
  uv run python -m scripts.level_plan_intent_replay \
    --plans contracts/level-plans/v2/examples/active_kr.yaml \
    --account-ref acct_0123456789abcdef0123456789abcdef \
    --now 2026-12-02T01:00:00+00:00 --expect-sends 1
  ```

  The default replay is a trigger delivered twice, a reconnect replay, a restated
  row (a later batch that keeps the plan version, so the same plan), a newer version
  of the symbol and a trigger for the old one; it must print one order sent, the
  duplicate, the reconnect and the restated row as `replayed: true`, and the old
  version refused as `plan_version_stale`. Exit 1 means `--expect-sends` was not met.
  `--events FILE` takes `trigger`, `reconnect`, `restate`, `publish` and `settle` steps.
- **The entry order's key is `lps:<intent_id>`**: derived from the intent only, so a
  duplicate, reconnect or restated-row delivery of the same trigger reuses it and E1
  replays the first answer (the intent is keyed by market, symbol, plan version and
  KST day, not by the plan row). Fillwire must use that key for the intent's entry order.
- **`broker_final_filled_qty` and `ledger_filled_qty_lower_bound`**:
  `GET /execution-intents/intents/<id>` serves two different things in
  `exposure.orders[].cancel_evidence`.
  - `broker_final_filled_qty` is the broker's own total and is `null` (with
    `broker_final_filled_qty_reason`) unless it is proven; `null` means wait, it never
    means 0, and a missing fill notice is not "nothing traded". For `upbit_live` it is
    the broker's executed volume once the order is read in a final state. For
    `kis_mock` the database holds no order-level broker total (that source is follow-up
    hk 8029), so a number is served only for a single order that the ledger *proves*
    filled in full (see the lower bound below); a confirmed cancel, an expiry or a
    partial fill answer `null`.
  - `ledger_filled_qty_lower_bound` is what the execution ledger *proves* the order
    filled, with `ledger_filled_qty_lower_bound_basis` (`execution_ledger_fill_notices`).
    It is **a lower bound**: a fill not ingested yet is absent, so the broker may have
    filled more, never less. **Size a dependent sell from this value only**: it can
    under-sell, never over-sell. `"0"` is a real lower bound, not a final zero. For
    `kis_mock` it is the broker's cumulative row once the ledger has one, otherwise the
    **largest single** fill notice, never their sum: fillwire and the in-app monitor
    can each write one execution (ROB-1379), so adding notices could count a fill twice
    until a reconcile books the order; two equal partial fills cannot be told from one
    fill written twice, so the bound may be smaller than what was filled. For
    `upbit_live` it is the ledger fills of the order's uuid, capped by the broker's
    executed volume wherever the broker has read the order. **Limit:** an Upbit order
    the broker has never read is the ledger's figure alone, and two websocket producers
    writing one trade twice before a reconcile are not excluded there (the Upbit
    producers' `fill_seq` derivation was not verified). It is `null` (with
    `ledger_filled_qty_lower_bound_reason`) only when the fills cannot be tied to the
    order for certain or the evidence carries none (`no_ledger_evidence`); treat `null`
    as "do not size from it yet".

## Issuing the intents of a level plan version (hk 8214)

`POST /execution-intents/level-plans/{plan_id}/versions/{version}/intents` runs the
hk 8004/8063 issuer for one stored `public.level_plans` row and answers with the intent
id of each leg. Fillwire stratrun (hk 8215) calls it, then sends the entry order with
the journal key it returns (`lps:<intent_id>`).

- **Gates, in order, before any read:** `EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED`
  (off: 404), the token (403/401), `EXECUTION_INTENT_GATEWAY_ENABLED=true` (else 403
  `gateway_disabled`) and the confirm header `X-Execution-Intent-Confirm:
  lp:<plan_id>:<version>` (else 403 `confirm_required`). Issuing may send the cancel of
  the plan's own working order, so it takes the same per-call confirmation as a child.
- **Body** (closed; any other field is 422): `position` (the broker-confirmed holding,
  default 0); for a reduce row also `delivery` (`pre_submit` or `trigger`) and `legs`
  (`target`, `stop`; each with `sellable` and, for a triggered leg, the `quote` that
  fired it). A buy row takes no `delivery` or `legs`. The body cannot name an account,
  price or quantity: the account is the configured kis_mock account, everything else
  is the plan row's.
- **Answer** (200): `intents[]`, one per leg (`leg` is null for a buy). Each is
  `status: issued | existing | refused`. `issued` and `existing` carry `intent_id`,
  `journal_key`, `expires_at`, `max_quantity`, `limit_price_krw` and, for a reduce,
  `order_price`. `refused` carries the issuer's closed `reason` and `detail`. 404 means
  no such plan (`plan_not_found`) or the row is not that version
  (`plan_version_not_found`); 422 is a bad body (`duplicate_leg`); 503 is an
  unavailable store.
- **Idempotent.** The intent id is a function of (market, symbol, plan version, KST
  issue day, leg). Asking again for the same version on the same day returns
  `existing` with the same `intent_id` and `journal_key`; it never stores a second
  intent and the E1 journal replays the first answer for a repeated order key.
- **Superseded versions are refused.** If a newer version of the symbol exists the
  answer is `refused / plan_version_stale` and nothing is stored. The gateway repeats
  the rule at reservation and just before sending.
- **Expiry rule.** `expires_at` = the earlier of the plan's own `valid_until` and the
  close of the KRX regular session of the **KST issue day**. A plan is valid for
  several sessions; an intent is not, and it is never more than 24 hours out, so the E1
  insert trigger (`20261101_rob1440_intent_gw`) is untouched. While the plan stays
  active, ask again on the next session day: that is a new intent (new id) that
  expires at that day's close. A holiday, a day the calendar cannot classify, or a
  request at or after the close is `refused / session_closed` or `calendar_unknown`.
  Open the next session's intent before its open if the order is to rest from the
  start; the issue day is the KST date of the request.
- The served gateway now carries the v3 plan guard (it was built without one, so every
  v3 submit was refused `plan_guard_unavailable`), which is what lets the entry order
  of an issued intent reach the forwarder.
