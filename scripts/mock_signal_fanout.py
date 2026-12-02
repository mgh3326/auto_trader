"""Record, inspect and manually fan out one mock-only equity signal."""

import argparse
import asyncio
import hashlib
import hmac
import json
import math
import os
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text

from app.services.mock_signal_fanout import (
    BATCH_PRODUCTS,
    Signal,
    append_event,
    bind_batch_order,
    bind_confirmation,
    get_signal,
    project_signal,
    record_signal,
)

NATIVE_ROUTES = {
    "kiwoom_mock_kr": "kiwoom_mock_place_order",
    "kiwoom_mock_us": "kiwoom_mock_us_place_order",
    "kis_mock": "kis_mock_place_order",
    "nh_mock": "nh_mock_place_order",
}
PRODUCTS = {
    **BATCH_PRODUCTS,
    "kiwoom_mock_kr": "kr_equity",
    "kiwoom_mock_us": "us_equity",
    "nh_mock": "kr_equity",
}
ROUTES = (*BATCH_PRODUCTS, *NATIVE_ROUTES)


def route_plan(signal: Signal, route: str, moment: datetime) -> str:
    from app.services.market_events.session_calendar import regular_session_bounds

    if route == "kis_mock":
        supported = signal.product in {"kr_equity", "us_equity"}
    else:
        supported = PRODUCTS[route] == signal.product
    if not supported:
        return "unsupported_product"
    if route in BATCH_PRODUCTS:
        return "batch_runner_only"
    if signal.side not in {"buy", "sell"}:
        return "unsupported_side"
    if signal.session_name != "regular":
        return "unsupported_session"
    market = "kr" if signal.product == "kr_equity" else "us"
    bounds = regular_session_bounds(market, moment.date())
    if bounds is None or not bounds[0] <= moment < bounds[1]:
        return "outside_regular_session"
    if signal.product == "kr_equity" and not re.fullmatch(
        r"[0-9A-Z]{6}", signal.symbol
    ):
        return "invalid_symbol"
    if signal.product == "us_equity" and not re.fullmatch(
        r"[A-Z]{1,5}(?:\.[A-Z])?", signal.symbol
    ):
        return "invalid_symbol"
    return "eligible_for_native_checks"


async def native_place(
    route: str, signal: Signal, quantity: int, price: Decimal
) -> dict:
    from fastmcp import FastMCP
    from fastmcp.tools.base import ToolResult

    from app.mcp_server.tooling import (
        orders_kis_variants,
        orders_kiwoom_us_variants,
        orders_kiwoom_variants,
        orders_nh_mock_variants,
    )

    register = {
        "kiwoom_mock_kr": orders_kiwoom_variants.register,
        "kiwoom_mock_us": orders_kiwoom_us_variants.register,
        "kis_mock": orders_kis_variants.register_kis_mock_order_tools,
        "nh_mock": orders_nh_mock_variants.register,
    }
    tool_host = FastMCP("mock-signal-fanout")
    register[route](tool_host)
    params = {
        "symbol": signal.symbol,
        "side": signal.side,
        "quantity": quantity,
        "price": int(price) if signal.product == "kr_equity" else float(price),
        "dry_run": False,
        "confirm": True,
    }
    if route == "nh_mock":
        params["idempotency_key"] = signal.signal_id.hex
    else:
        params.update(strategy=signal.strategy, rung=signal.signal_id.hex)
    result = await tool_host.call_tool(NATIVE_ROUTES[route], params)
    if isinstance(result, ToolResult) and result.structured_content is not None:
        return result.structured_content
    return {}


def nh_mock_route_enabled(mcp_enabled: bool) -> bool:
    """NH mock route gate: the MCP surface flag plus the shared Stage 2 readiness."""
    from app.services.nhplug_mock.readiness import Stage2Disabled, Stage2Readiness

    if not mcp_enabled:
        return False
    try:
        Stage2Readiness.from_env().assert_ready()
    except Stage2Disabled:
        return False
    return True


def native_lookup_keys(
    route: str, signal: Signal, quantity: int, price: Decimal, moment: datetime
) -> list[str]:
    rung = signal.signal_id.hex
    if route == "nh_mock":
        return [rung]
    if route == "kis_mock":
        from app.core.timezone import KST
        from app.mcp_server.tooling.shared import resolve_market_type
        from app.services.kis_mock_attribution import mint_correlation_id
        from app.services.market_events.session_calendar import regular_session_bounds

        market = "kr" if signal.product == "kr_equity" else "us"
        _, symbol = resolve_market_type(signal.symbol, None)
        bounds = regular_session_bounds(market, moment.date())
        last_moment = bounds[1] - timedelta(microseconds=1) if bounds else moment
        # A US regular session can cross midnight in Korea, where KIS dates its keys.
        return [
            mint_correlation_id(
                symbol=symbol,
                side=signal.side,
                price=float(price),
                quantity=float(quantity),
                kst_trade_day=day,
                rung=int.from_bytes(hashlib.sha256(rung.encode()).digest(), "big"),
            )
            for day in sorted(
                {
                    point.astimezone(KST).date().isoformat()
                    for point in (moment, last_moment)
                }
            )
        ]

    from app.services.kiwoom_mock_attribution import (
        ACCOUNT_SCOPE,
        ACCOUNT_SCOPE_US,
        mint_correlation_id,
    )
    from app.services.kiwoom_mock_order_ledger_service import (
        kr_trading_day,
        us_trading_day,
    )

    is_us = route == "kiwoom_mock_us"
    day = (us_trading_day if is_us else kr_trading_day)(moment)
    return [
        mint_correlation_id(
            account_scope=ACCOUNT_SCOPE_US if is_us else ACCOUNT_SCOPE,
            symbol=signal.symbol,
            side=signal.side,
            price=float(price) if is_us else int(price),
            quantity=quantity,
            kst_trade_day=f"{day[:4]}-{day[4:6]}-{day[6:]}",
            rung=rung,
        )
    ]


# Reasons a fan-out records for a route that provably did not send. A handler's
# error_code outside this set is not trusted as a reason: it collapses to
# ``native_not_submitted``, so free text never becomes a closed reason.
NOT_SUBMITTED_REASONS = frozenset(
    {
        "native_not_submitted",
        "preview_failed",
        "price_guard",
        "attribution_required",
        "signal_record_unavailable",
    }
)
# KIS reports its pre-reservation failures as free text only. The preview stage
# runs before any intent reservation or POST, so its refusal is provably unsent
# when the result also carries no ledger or send-intent evidence.
KIS_PREVIEW_FAILED_PREFIX = "Order preview failed: "
KIS_PRICE_GUARD_TEXT = "exceeds current price"
SEND_EVIDENCE_KEYS = (
    "ledger_id",
    "ledger_row_id",
    "ledger_status",
    "status",
    "idempotency_key",
    "broker_order_id",
    "order_id",
    "intent_row_id",
    "send_intent_id",
)


def _kis_preview_refusal(route: str, result: dict) -> str | None:
    if route != "kis_mock" or result.get("success") is not False:
        return None
    if any(result.get(key) not in (None, "") for key in SEND_EVIDENCE_KEYS):
        return None
    error = result.get("error")
    if not isinstance(error, str) or not error.startswith(KIS_PREVIEW_FAILED_PREFIX):
        return None
    if KIS_PRICE_GUARD_TEXT in error:
        return "price_guard"
    return "preview_failed"


def _handler_proves_not_sent(result: dict) -> bool:
    # Kiwoom (KR/US) sets these together on a pre-POST refusal for an identity
    # the call created. A replayed identity that an earlier attempt may have
    # sent omits ``status`` or reports ``reconcile_required``, so it stays
    # ambiguous.
    return (
        result.get("success") is False
        and result.get("status") == "not_submitted"
        and result.get("reconcile_required") is False
    )


def _handler_not_submitted_reason(result: dict) -> str:
    code = result.get("error_code")
    if isinstance(code, str) and code in NOT_SUBMITTED_REASONS:
        return code
    return "native_not_submitted"


def dispatch_outcome(route: str, result: dict) -> tuple[str, str | None, str | None]:
    ledger_id = result.get("ledger_id", result.get("ledger_row_id"))
    key = str(ledger_id) if type(ledger_id) is int and ledger_id > 0 else None
    status = result.get("status", result.get("ledger_status"))
    if result.get("ledger_tracking_unavailable") is True:
        return "uncertain", key, None
    if (
        route == "kiwoom_mock_us"
        and status == "submitted"
        and result.get("ledger_status") == "accepted"
        and key is not None
    ):
        return "accepted", key, None
    if (
        route == "nh_mock"
        and status == "rejected_before_send"
        and result.get("sent") is False
    ):
        reason = result.get("error")
        if not isinstance(reason, str) or not re.fullmatch(
            r"[a-z][a-z0-9_]{0,63}", reason
        ):
            reason = "native_not_submitted"
        return "not_submitted", key, reason
    kis_reason = _kis_preview_refusal(route, result)
    if kis_reason is not None:
        return "not_submitted", key, kis_reason
    if status == "not_submitted":
        if _handler_proves_not_sent(result):
            return "not_submitted", key, _handler_not_submitted_reason(result)
        return "uncertain", key, None
    if status in {
        "accepted",
        "rejected",
        "canceled",
        "filled",
        "partially_filled",
        "cancelled",
    }:
        return status, key, None
    return "uncertain", key, None


async def fan_out(sessions, signal: Signal, args: argparse.Namespace) -> dict:
    from app.core.config import settings

    if args.confirm and (
        args.quantity is None
        or not 0 < args.quantity <= 2**53
        or args.price is None
        or not args.price.is_finite()
        or args.price <= 0
        or not math.isfinite(float(args.price))
        or Decimal(str(float(args.price))) != args.price
        or (
            signal.product == "kr_equity"
            and args.price != args.price.to_integral_value()
        )
    ):
        raise ValueError("confirm requires a positive quantity and valid limit price")
    enabled = {
        "kiwoom_mock_kr": settings.kiwoom_mock_enabled,
        "kiwoom_mock_us": settings.kiwoom_mock_us_enabled,
        "kis_mock": settings.kis_mock_enabled,
        "nh_mock": nh_mock_route_enabled(settings.nh_mock_mcp_enabled),
    }
    configured_accounts = {
        "kiwoom_mock_kr": ("kiwoom", settings.kiwoom_mock_account_no),
        "kiwoom_mock_us": ("kiwoom", settings.kiwoom_mock_us_account_no),
        "kis_mock": ("kis", settings.kis_mock_account_no),
        "nh_mock": ("nh", os.getenv("NHPLUG_MOCK_ACCOUNT_NO")),
    }
    account_refs = {
        route: hmac.digest(
            settings.SECRET_KEY.encode(),
            f"mock-fanout:{broker}:{account.strip()}".encode(),
            "sha256",
        ).hex()
        for route, (broker, account) in configured_accounts.items()
        if account and account.strip()
    }
    now = datetime.now(UTC)
    plans = {route: route_plan(signal, route, now) for route in ROUTES}
    for route, is_enabled in enabled.items():
        if plans[route] == "eligible_for_native_checks":
            if not is_enabled:
                plans[route] = "mock_gate_disabled"
            elif route not in account_refs:
                plans[route] = "mock_account_unconfigured"
    if not args.confirm:
        return {"signal_id": signal.signal_id, "plan": plans}
    async with sessions.begin() as session:
        await bind_confirmation(session, signal.signal_id, args.quantity, args.price)
    for route, disposition in plans.items():
        account_ref = account_refs.get(route, "unbound")
        if disposition != "eligible_for_native_checks":
            async with sessions.begin() as session:
                await append_event(
                    session, signal.signal_id, route, account_ref, "shadow", disposition
                )
            continue
        async with sessions.begin() as result_session:
            # Kiwoom already holds its native shared-account lock through the POST.
            if route in {"kis_mock", "nh_mock"}:
                await result_session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:account_ref), 7314)"),
                    {"account_ref": account_ref},
                )
            async with sessions.begin() as claim_session:
                moment = datetime.now(UTC)
                disposition = route_plan(signal, route, moment)
                if disposition != "eligible_for_native_checks":
                    await append_event(
                        claim_session,
                        signal.signal_id,
                        route,
                        account_ref,
                        "shadow",
                        disposition,
                    )
                    continue
                claimed = await append_event(
                    claim_session,
                    signal.signal_id,
                    route,
                    account_ref,
                    "claimed",
                    "pending",
                    lookup_keys=native_lookup_keys(
                        route, signal, args.quantity, args.price, moment
                    ),
                )
            if not claimed:
                continue
            try:
                result = await native_place(route, signal, args.quantity, args.price)
            except Exception:
                # An exception never proves absence: a handler's pre-send proof
                # is a returned result, which an exception cannot carry. It stays
                # uncertain (empty result), never not_submitted.
                result = {}
            status, ledger_key, reason = dispatch_outcome(route, result)
            await append_event(
                result_session,
                signal.signal_id,
                route,
                account_ref,
                "result",
                status,
                ledger_key,
                reason_code=reason,
            )
    async with sessions() as session:
        return await project_signal(session, signal.signal_id)


async def execute(args: argparse.Namespace) -> dict:
    from app.core.db import AsyncSessionLocal

    if args.command == "record":
        signal = Signal(
            args.signal_id,
            args.product,
            args.session,
            args.symbol,
            args.side,
            args.strategy,
            args.reference_price,
            args.observed_at,
        )
        async with AsyncSessionLocal.begin() as session:
            await record_signal(session, signal)
        return {"signal_id": signal.signal_id}
    if args.command == "bind-batch":
        async with AsyncSessionLocal.begin() as session:
            await bind_batch_order(
                session,
                args.signal_id,
                args.route,
                args.account_ref,
                args.client_order_id,
            )
        return {"signal_id": args.signal_id}
    async with AsyncSessionLocal() as session:
        if args.command == "show":
            return await project_signal(session, args.signal_id)
        signal = await get_signal(session, args.signal_id)
    return await fan_out(AsyncSessionLocal, signal, args)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record")
    record.add_argument("signal_id", type=UUID)
    record.add_argument(
        "--product", choices=("kr_equity", "us_equity", "crypto"), required=True
    )
    record.add_argument("--session", required=True)
    record.add_argument("--symbol", required=True)
    record.add_argument(
        "--side", choices=("buy", "sell", "short", "cover"), required=True
    )
    record.add_argument("--strategy", required=True)
    record.add_argument("--reference-price", type=Decimal, required=True)
    record.add_argument("--observed-at", type=datetime.fromisoformat, required=True)
    bind = commands.add_parser("bind-batch")
    bind.add_argument("signal_id", type=UUID)
    bind.add_argument("route", choices=sorted(BATCH_PRODUCTS))
    bind.add_argument("account_ref")
    bind.add_argument("client_order_id")
    commands.add_parser("show").add_argument("signal_id", type=UUID)
    fanout = commands.add_parser("fan-out")
    fanout.add_argument("signal_id", type=UUID)
    mode = fanout.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--confirm", action="store_true")
    fanout.add_argument("--quantity", type=int)
    fanout.add_argument("--price", type=Decimal)
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(execute(args)), default=str, indent=2))
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
