"""Manual Bithumb pilot. Order commands preview unless explicitly confirmed."""

import argparse
import asyncio
import json
from datetime import datetime

from app.services.brokers.bithumb.pilot_policy import (
    KST,
    OrderIntent,
    PilotRejected,
    authorize,
    decimal_amount,
    verify_locked_limits,
)
from app.services.pilot_safety.alerts import alert, finish_alerts


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("lifecycle-probe", "small-exec"):
        order = modes.add_parser(mode, allow_abbrev=False)
        order.add_argument("market")
        order.add_argument("price")
        order.add_argument("quantity")
        order.add_argument("--confirm", action="store_true")
        if mode == "small-exec":
            order.add_argument("--side", choices=("bid", "ask"), required=True)
            order.add_argument("--post-only", action="store_true")
    modes.add_parser("status", allow_abbrev=False).add_argument(
        "--refresh", action="store_true"
    )
    modes.add_parser("kill", allow_abbrev=False).add_argument(
        "--confirm", action="store_true"
    )
    return parser.parse_args()


async def _run(args: argparse.Namespace) -> dict:
    verify_locked_limits()
    intent = None
    if args.mode in ("lifecycle-probe", "small-exec"):
        probe = args.mode == "lifecycle-probe"
        intent = OrderIntent(
            args.market,
            "bid" if probe else args.side,
            decimal_amount(args.price),
            decimal_amount(args.quantity),
            probe or args.post_only,
            probe,
        )
        notional = intent.validate()
        if not args.confirm:
            return {"mode": args.mode, "dry_run": True, "notional_krw": str(notional)}
    if args.mode == "kill" and not args.confirm:
        return {"mode": "kill", "dry_run": True}

    import httpx

    from app.core.config import settings
    from app.core.db import build_engine
    from app.services.brokers.bithumb.pilot import Pilot
    from app.services.brokers.bithumb.pilot_client import PilotClient
    from app.services.brokers.bithumb.pilot_journal import locked_journal

    if intent is not None:
        authorize(settings.BITHUMB_LIVE_PILOT_ENABLED, args.confirm, datetime.now(KST))
    refresh = args.mode == "status" and args.refresh
    engine = build_engine()
    try:
        async with locked_journal(engine) as journal:
            if args.mode == "kill":
                await journal.append("kill", None, {})
                alert("kill", "P5 pilot killed", event_key="p5:kill")
                return {"killed": True}
            if intent is not None or refresh:
                key = settings.BITHUMB_API_KEY
                secret = settings.BITHUMB_API_SECRET
                async with httpx.AsyncClient(
                    timeout=5, follow_redirects=False, trust_env=False
                ) as http:
                    client = PilotClient(
                        key.get_secret_value() if key else "",
                        secret.get_secret_value() if secret else "",
                        http,
                    )
                    pilot = Pilot(journal, client, settings.BITHUMB_LIVE_PILOT_ENABLED)
                    if intent is not None:
                        claim = await pilot.execute(intent, confirm=args.confirm)
                        events = [
                            row
                            for row in await journal.events()
                            if row["claim"] == claim
                        ]
                        return {
                            "claim": claim,
                            "terminal": any(
                                row["kind"] == "terminal" for row in events
                            ),
                            "events": events,
                        }
                    outcomes = await pilot.recover()
                    return {"recovery": outcomes, "events": await journal.events()}
            return {"events": await journal.events()}
    finally:
        await engine.dispose()


def main() -> int:
    args = _arguments()
    try:
        result = asyncio.run(finish_alerts(_run(args)))
    except PilotRejected:
        print(json.dumps({"error": "pilot_request_rejected"}))
        return 1
    except Exception:
        print(json.dumps({"error": "pilot_operation_failed"}))
        return 1
    print(json.dumps(result, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
