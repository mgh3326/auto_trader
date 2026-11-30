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
    from app.services.brokers.binance.usdm_demo_live_pair.daily import (
        build_daily_report,
    )
    from app.services.brokers.binance.usdm_demo_live_pair.live_income import (
        live_leg_evidence,
    )
    from app.services.brokers.binance.usdm_demo_live_pair.runner import PairRunner

    client = BinanceFuturesDemoExecutionClient.from_env()
    live_client, live_reader_client = (None, None)
    try:
        async with AsyncSessionLocal() as session:
            actions = await read_p4_actions(session, fingerprint)
            runner = PairRunner(client, session)
            if mode == "preview":
                return {
                    "mode": "preview",
                    "results": await runner.run(actions, plan_only=True),
                }
            if mode == "run":
                return {"mode": "run", "results": await runner.run(actions)}
            if mode == "status":
                rows = []
                for action in actions:
                    row = await runner.row_for(action)
                    rows.append(
                        {
                            "claim_key": action.claim_key,
                            "symbol": action.symbol,
                            "demo_state": None if row is None else row.lifecycle_state,
                        }
                    )
                return {"mode": "status", "pairs": rows}
            # report
            live_client, live_reader_client = _live_reader()
            live_reader = None
            if live_reader_client is not None:

                async def live_reader(action, every):  # type: ignore[no-redef]
                    return await live_leg_evidence(live_reader_client, action, every)

            report = await build_daily_report(
                runner,
                actions,
                day=day or dt.datetime.now(dt.UTC).date(),
                live_reader=live_reader,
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
    unresolved = any(
        item.get("outcome") == "unresolved" for item in result.get("results", [])
    )
    return 1 if unresolved else 0


if __name__ == "__main__":
    sys.exit(main())
