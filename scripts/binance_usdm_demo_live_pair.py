"""Manual demo shadow of the USD-M live pilot (hk 7516).

Modes:
  preview   read-only plan of every P4 live action on the DEMO account
  run       place the demo mirror legs (requires --confirm)
  status    per-pair ledger claim state, read only
  report    daily live-versus-demo JSON (read only; live income read-only)

Default off: BINANCE_DEMO_LIVE_PAIR_ENABLED must be exactly "true". Demo
placement also needs BINANCE_FUTURES_DEMO_ENABLED=true and the demo credentials.
The live account is never placed on; the P4 journal is read with SELECT only.
No scheduler registration exists for this command.

TREND-TSMOM-v1 shares the demo account (hk 7643). Every mode reads the TREND
lane's state with SELECT only, through the TREND state service's read methods,
and skips symbols TREND owns (outcome ``skipped``, closed reason). If that read
fails, ``preview``/``run`` block every pair (outcome ``blocked``) and exit 1.
This command never writes TREND state and never orders on a TREND symbol.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from app.services.brokers.binance.usdm_demo_live_pair.constants import (
    P4_FINGERPRINT_ENV,
    assert_locked,
    pair_enabled,
)
from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import read_p4_actions


class PairRefused(RuntimeError):
    """A fail-closed condition whose message is safe to print."""


def _fingerprint() -> str:
    value = os.environ.get(P4_FINGERPRINT_ENV, "")
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise PairRefused(
            f"{P4_FINGERPRINT_ENV} must be the 64-hex P4 account fingerprint"
        )
    return value


def trend_lane_reader(service: Any) -> Any:
    """SELECT-only TREND lane reader over the TREND state service's read methods.

    Owned symbols: every active signal (reserved entry, holding, uncertain) and
    the signal of every non-terminal intent. Proven holding windows let a skip
    stay stable after TREND exits. A non-terminal intent whose signal cannot be
    found makes the read incomplete, so it raises and the pair fails closed.
    """
    from app.services.brokers.binance.usdm_demo_live_pair.trend_lane import (
        HeldWindow,
        TrendLane,
        TrendLaneUnreadable,
    )

    async def read() -> TrendLane:
        active = await service.list_active_signals()
        intents = await service.list_unresolved_intents()
        held = await service.list_held_signal_windows()
        symbol_by_key = {s.signal_key: s.symbol for s in (*active, *held)}
        owned = {s.symbol for s in active}
        for intent in intents:
            symbol = symbol_by_key.get(intent.signal_key)
            if symbol is None:
                signal = await service.get_signal(intent.signal_key)
                if signal is None:
                    raise TrendLaneUnreadable("TREND intent without its signal")
                symbol = signal.symbol
                symbol_by_key[intent.signal_key] = symbol
            owned.add(symbol)
        windows = tuple(
            HeldWindow(symbol=s.symbol, start=s.entered_at, end=s.exit_at)
            for s in held
            if s.entered_at is not None
        )
        return TrendLane(active_symbols=frozenset(owned), held_windows=windows)

    return read


def _live_reader() -> tuple[Any, Any]:
    """Build the read-only live income reader, or ``(None, None)`` when unconfigured."""
    from app.services.brokers.binance.usdm_live_pilot.config import PilotSettings
    from app.services.brokers.binance.usdm_live_pilot.readiness import ReadinessClient

    try:
        settings = PilotSettings(_env_file=None)  # type: ignore[call-arg]
    except Exception:  # noqa: BLE001 - settings errors are reported by class only
        return None, None
    client = ReadinessClient(
        settings.key.get_secret_value(), settings.secret.get_secret_value()
    )
    return client, client


async def _run(
    mode: str, *, confirm: bool, day: dt.date | None, out: Path | None
) -> dict[str, Any]:
    if not pair_enabled():
        raise PairRefused("set BINANCE_DEMO_LIVE_PAIR_ENABLED=true to opt in")
    assert_locked()
    fingerprint = _fingerprint()
    if mode == "run" and not confirm:
        raise PairRefused("run places demo orders and requires --confirm")

    from app.core.db import AsyncSessionLocal
    from app.services.brokers.binance.futures_demo.execution_client import (
        BinanceFuturesDemoExecutionClient,
    )
    from app.services.brokers.binance.trend.state import TrendStateService
    from app.services.brokers.binance.usdm_demo_live_pair.daily import (
        build_daily_report,
    )
    from app.services.brokers.binance.usdm_demo_live_pair.live_income import (
        live_leg_evidence,
    )
    from app.services.brokers.binance.usdm_demo_live_pair.runner import PairRunner
    from app.services.brokers.binance.usdm_demo_live_pair.trend_lane import (
        BLOCK_TREND_UNREADABLE,
        trend_skip_reason,
    )

    client = BinanceFuturesDemoExecutionClient.from_env()
    live_client, live_reader_client = (None, None)
    try:
        async with AsyncSessionLocal() as session:
            actions = await read_p4_actions(session, fingerprint)
            runner = PairRunner(
                client,
                session,
                trend_lane=trend_lane_reader(TrendStateService(AsyncSessionLocal)),
            )
            if mode == "preview":
                return {
                    "mode": "preview",
                    "results": await runner.run(actions, plan_only=True),
                }
            if mode == "run":
                return {"mode": "run", "results": await runner.run(actions)}
            if mode == "status":
                lane, lane_error = await runner.read_trend_lane()
                rows = []
                for action in actions:
                    row = await runner.row_for(action)
                    if row is not None:
                        pair_state, reason = "claimed", None
                    elif lane is None:
                        pair_state, reason = "blocked", BLOCK_TREND_UNREADABLE
                    else:
                        reason = trend_skip_reason(action, lane, actions)
                        pair_state = "skipped" if reason else "not_mirrored"
                    rows.append(
                        {
                            "claim_key": action.claim_key,
                            "symbol": action.symbol,
                            "demo_state": None if row is None else row.lifecycle_state,
                            "pair_state": pair_state,
                            "reason": reason,
                        }
                    )
                return {
                    "mode": "status",
                    "trend_lane": "read" if lane is not None else "unreadable",
                    "trend_lane_error": lane_error,
                    "pairs": rows,
                }
            # report
            live_client, live_reader_client = _live_reader()
            live_reader = None
            if live_reader_client is not None:

                async def live_reader(action, every):  # type: ignore[no-redef]
                    return await live_leg_evidence(live_reader_client, action, every)

            lane, _ = await runner.read_trend_lane()
            report = await build_daily_report(
                runner,
                actions,
                day=day or dt.datetime.now(dt.UTC).date(),
                live_reader=live_reader,
                trend_lane=lane,
            )
            report["live_reader"] = (
                "configured" if live_reader is not None else "unconfigured"
            )
            if out is not None:
                out.write_text(
                    json.dumps(report, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            return report
    finally:
        await client.aclose()
        if live_client is not None:
            await live_client.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("mode", choices=("preview", "run", "status", "report"))
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="authorize demo orders for this invocation",
    )
    parser.add_argument(
        "--date",
        type=dt.date.fromisoformat,
        default=None,
        help="UTC day for report (YYYY-MM-DD)",
    )
    parser.add_argument(
        "--out", type=Path, default=None, help="write the report JSON to this path"
    )
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(
            _run(args.mode, confirm=args.confirm, day=args.date, out=args.out)
        )
    except PairRefused as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    except Exception as exc:  # noqa: BLE001 - print the class only; HTTP errors can carry signed URLs
        print(
            json.dumps(
                {
                    "error": type(exc).__name__,
                    "next_action": "check status and reconcile by claim",
                }
            )
        )
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    failed = any(
        item.get("outcome") in {"unresolved", "blocked"}
        for item in result.get("results", [])
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
