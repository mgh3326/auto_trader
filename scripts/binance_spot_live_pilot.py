"""P7 manual pilot controls; no scheduler and no order placement command."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
from datetime import UTC, datetime
from typing import Any

from app.services.brokers.binance.spot_live_pilot import constants
from app.services.brokers.binance.spot_live_pilot.client import ClientError, SpotClient
from app.services.brokers.binance.spot_live_pilot.journal import open_journal
from app.services.brokers.binance.spot_live_pilot.operations import (
    Confirmation,
    OperationRefused,
    PilotOperations,
)
from app.services.brokers.binance.spot_live_pilot.projection import (
    ProjectionError,
    project,
)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Binance 현물 P7 파일럿 수동 관리")
    sub = result.add_subparsers(dest="mode", required=True)
    sub.add_parser("readiness", help="키 권한과 계좌 결속 확인")
    sub.add_parser("status", help="파일럿 잔량과 한도 조회")
    kill = sub.add_parser("kill", help="신규 주문 중지 래치 기록")
    kill.add_argument("--reason", required=True)
    reconcile = sub.add_parser("reconcile", help="소유 주문 한 건을 GET으로만 대사")
    reconcile.add_argument("--client-order-id", required=True)
    reconcile.add_argument("--request-id", required=True)
    reconcile.add_argument("--confirm", required=True)
    return result


def _fingerprint() -> str:
    value = os.environ.get("BINANCE_SPOT_LIVE_PILOT_ACCOUNT_FINGERPRINT", "")
    if not value:
        raise OperationRefused("account_fingerprint_missing")
    return value


def _database_url() -> str:
    # Use the same resolved configuration as the rest of the application.
    from app.core.config import settings

    value = settings.DATABASE_URL
    if not value:
        raise OperationRefused("database_url_missing")
    return value


def _client() -> SpotClient:
    return SpotClient(
        os.environ.get("BINANCE_SPOT_LIVE_PILOT_API_KEY", ""),
        os.environ.get("BINANCE_SPOT_LIVE_PILOT_API_SECRET", ""),
        _fingerprint(),
    )


async def run(args: argparse.Namespace) -> dict[str, Any]:
    constants.assert_limits_locked()
    if args.mode == "kill":
        reason = args.reason.strip()
        if not reason or len(reason) > 500:
            raise OperationRefused("kill_reason_invalid")
        async with open_journal(
            _database_url(), _fingerprint(), lease=False
        ) as journal:
            kill_state = await journal.kill("p7k-" + secrets.token_hex(12), reason)
            if kill_state not in {"kill", "kill_pending"}:
                raise OperationRefused("kill_not_recorded")
        return {"status": "killed" if kill_state == "kill" else "kill_pending"}

    confirmation: Confirmation | None = None
    if args.mode == "reconcile":
        confirmation = Confirmation(args.request_id, args.confirm)
        confirmation.check()  # Before a client, journal or database is opened.
    elif (
        args.mode == "status"
        and os.environ.get("BINANCE_SPOT_LIVE_PILOT_ENABLED") != "true"
    ):
        return {"ready": False, "reason": "pilot_gate_closed"}

    client = _client()
    try:
        await client.readiness()
        if args.mode == "readiness":
            return {"ready": True, "reason": None}
        async with open_journal(
            _database_url(), _fingerprint(), lease=args.mode == "reconcile"
        ) as journal:
            if args.mode == "reconcile":
                if confirmation is None:
                    raise OperationRefused("confirmation_missing")
                return await PilotOperations(journal, client).reconcile(
                    args.client_order_id, confirmation
                )
            snapshot = project(await journal.events(), now=datetime.now(UTC))
            limits = constants.LOCKED_LIMITS
            return {
                "ready": True,
                "reason": None,
                "killed": await journal.killed(),
                "orders_today": snapshot.orders_today,
                "held_base": {
                    key: str(value) for key, value in snapshot.held_base.items()
                },
                "open_buy_cost_usdt": str(snapshot.open_buy_cost_usdt),
                "held_cost_usdt": str(snapshot.held_cost_usdt)
                if snapshot.held_cost_usdt is not None
                else None,
                "realized_pnl_today_usdt": str(snapshot.realized_pnl_today_usdt)
                if snapshot.realized_pnl_today_usdt is not None
                else None,
                "uncertain_symbols": sorted(snapshot.uncertain_symbols),
                "limits": {
                    "symbols": sorted(limits.symbols),
                    "disabled_symbols": dict(limits.disabled_symbols),
                    "order_usdt": str(limits.order_notional_usdt),
                    "daily_orders": limits.orders_per_kst_day,
                    "held_cost_usdt": str(limits.held_cost_and_open_buys_usdt),
                    "daily_loss_usdt": str(limits.daily_realized_loss_usdt),
                },
            }
    finally:
        await client.aclose()


def main() -> int:
    args = parser().parse_args()
    try:
        result = asyncio.run(run(args))
    except (ClientError, OperationRefused, ProjectionError) as exc:
        # These classes carry closed codes, not broker responses or credentials.
        print(json.dumps({"ready": False, "reason": str(exc)}, ensure_ascii=False))
        return 2
    except Exception:  # noqa: BLE001 - do not print database URLs or provider errors
        print(json.dumps({"ready": False, "reason": "pilot_unavailable"}))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result.get("status") == "kill_pending" else 0


if __name__ == "__main__":
    raise SystemExit(main())
