# ORB Alpaca Paper session

The foreground runner watches QQQ and NVDA through Alpaca IEX and uses the
shared opening-range breakout code from `research/orb_replay`. The frozen
hk 7262 backtest used SIP. The paper report keeps IEX signals and paper fill
P&L separate from the SIP historical artifact reference. The paper session has
no row in the 2016–2024 SIP backtest. The hk 7245 shadow can use the recorded
session date independently.

## Before the open

1. Obtain the passing hk 7262 frozen JSON from the research owner. The JSON
   requires `name`, `n` (1 or 2), `rvol_threshold`, `symbols`,
   `notional_usd`, `sizing` (`notional` or `whole_shares`),
   `rule_engine_revision`, `source_task` (7262), and
   `source_artifact_sha256` (64 lowercase hex characters). Whole-share sizing
   rounds down using the signal close. Compare the source digest to the
   accepted research artifact. The CLI prints the frozen file's own digest
   separately. The example under `tests/fixtures/orb_paper/` is test-only.
2. The named revision must be registered in the CLI and import the shared
   hk 7262 RVOL evaluator. The registry ships empty pending research delivery.
   Eligible runs measure current first-five-minute volume against the mean
   of the prior 14 XNYS opening volumes. Both windows use IEX. Each window
   requires all five bars, and a missing window or zero baseline blocks the
   entry. There is no minimum shadow history.
3. Use a foreground terminal before 09:30 ET on an XNYS session day. Configure
   the standard Alpaca paper credentials and both expected account suffixes.
   Configure data credentials through `ALPACA_DATA_API_KEY_ID` and
   `ALPACA_DATA_API_SECRET_KEY`. Use the existing app DB configuration for
   the paper ledger.

The default variant directory is
`~/work/at-research/orb-paper/variants/<name>.json`. Use `--variant-file` for
another path. The command's symbol list and notional must match the file.

```bash
python -m scripts.orb_paper_run --symbols QQQ,NVDA --notional-usd 1000 --variant <name> --dry-run
ORB_PAPER_RUNNER_ENABLED=true python -m scripts.orb_paper_run --symbols QQQ,NVDA --notional-usd 1000 --variant <name> --confirm
```

Dry-run is the default. With the env gate off it validates the frozen file
locally. With the gate on and the rule available it reads IEX and writes a
separate `<date>.dry-run.json` report without a trading connection. Confirmed
paper mode requires the exact env value `true`, `--confirm`, the fixed paper
endpoint, both account suffixes, and an active and unblocked paper account.

## During the session

The signal uses closed bars. A 09:58 ET signal can enter in the 09:59 minute.
When a signal arrives after its entry minute the runner records the delay.
At 10:00 ET, it checks the entry by client ID and retries a transient read
within the exit window. A terminal fill can produce one market exit reserved
against the exact entry in the shared ledger. For an open entry the runner requests
cancellation and waits briefly for a terminal result. A confirmed zero fill
is recorded as `not_filled`. A terminal partial fill can produce an exit for
its proven quantity. Broker and DB latency can move a send within its minute.
The report records both the target and observed timing through the signal,
send, broker, and journal fields. An unresolved entry or exit needs operator
review. The runner only submits during the regular session.

An unsettled competing sell can make the ORB exit fail with
`sell_reservation_refused`. Run `alpaca_paper_reconcile_orders` for the
competing sells, verify the exact ORB entry fill and remaining paper position,
and close the remaining position by hand if needed. The runner leaves these
competing holds for the evidence-based reconciler.

To stop, press Ctrl-C. Inspect both deterministic IDs by broker GET and
check the paper position, especially if the report shows an interrupted or
uncertain leg. A committed claim keeps its ID after a restart. The runner never
posts that order again. If a cancellation attempt lacked an acknowledgement,
a resume in the exit window can cancel after a fresh GET still shows an open
entry without a pending cancellation. A late or interrupted exit may leave a paper position
open. The foreground runner stops attempting new sends after the 10:00 minute.

## After the session

Check `~/work/at-research/orb-paper/<YYYY-MM-DD>.json` for order timestamps,
prices, ledger IDs and pending checks. IEX signal rows are in
`feeds.iex.symbols`. A gross USD P&L there requires matched quantities and
prices from both paper fills. The SIP section points to the frozen backtest
source digest, with session-level signal and P&L fields empty. Keep the
standalone shadow replay and its results with the same session date.

Review `not_filled`, `uncertain`, `reconcile_lag` and the associated next
checks. Use the existing `alpaca_paper_reconcile_orders` path for each listed
client order ID to resolve delayed evidence. Then check retro/v1
`manual_paper_orders` on venue `alpaca_paper` and the Factortrail reader.
The dedicated ORB namespace is `orbp-YYYYMMDD-<QQQ|NVDA>-<entry|exit>`.
The exit row carries the entry ID for pairing. The session JSON remains the
source for signal timing and broker fill timestamps.
