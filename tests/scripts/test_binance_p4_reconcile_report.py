import ast
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.services.brokers.binance.usdm_live_pilot.readiness import ReadinessClient
from scripts import binance_p4_reconcile_report as report


@pytest.mark.asyncio
@pytest.mark.parametrize("crossing_fill", [False, True])
async def test_p4_reconcile_signed_read_report(crossing_fill):
    now = datetime(2026, 12, 4, 8, 30, tzinfo=UTC)
    observed = now + timedelta(seconds=2)
    account = "upbit:upbit:" + "a" * 64
    started = datetime(2026, 12, 3, 23, 30, tzinfo=UTC)
    start = report.ms(started)
    signal = start // report.FOUR_HOUR_MS * report.FOUR_HOUR_MS
    boundary = report.ms(datetime(2026, 12, 4, tzinfo=UTC))
    key = report.ENTRY_KEY
    events = {
        f"claim:{key}": {
            "key": key,
            "signal_id": f"entry:BTCUSDT:{signal}",
            "symbol": "BTCUSDT",
            "side": "SELL",
            "qty": "0.001",
            "exit": False,
            "time": started.isoformat(),
            "reference": "59000",
            "limit_price": "58000",
        },
        f"outcome:{key}": {
            "status": "FILLED",
            "qty": "0.001",
            "avg_price": "58000",
            "notional": "58",
            "order_id": 91,
            "updateTime": start,
            "response_sha256": "hash",
        },
        "income:example": {"through": "2026-12-04T00:15:01+00:00", "net_cost": "0.1"},
        "assessment:one:BTCUSDT": {
            "symbol": "BTCUSDT",
            "reason": "exit_assessment_incomplete",
            "time": "2026-12-04T00:45:00+00:00",
        },
        "assessment:two:BTCUSDT": {
            "symbol": "BTCUSDT",
            "reason": "exit_assessment_incomplete",
            "time": "2026-12-04T01:15:00+00:00",
            "missing_input": "4h_klines",
        },
    }

    def respond(request):
        assert request.method == "GET"
        assert request.url.host == "fapi.binance.com"
        path = request.url.path
        params = request.url.params
        assert ("signature" in params) == (path != "/fapi/v1/klines")
        if path == "/fapi/v1/userTrades" and "orderId" not in params:
            assert params["startTime"] == str(report.ms(now))
            assert params["endTime"] == str(report.ms(observed))
            body = (
                [{"symbol": "BTCUSDT", "time": report.ms(now) + 1}]
                if crossing_fill
                else []
            )
        elif path == "/fapi/v1/userTrades":
            assert params["orderId"] == "91"
            body = [
                {
                    "symbol": "BTCUSDT",
                    "orderId": 91,
                    "id": 1,
                    "side": "SELL",
                    "qty": "0.002",
                    "price": "58000",
                    "commissionAsset": "USDT",
                    "commission": "0.058",
                    "time": start,
                }
            ]
        elif path == "/fapi/v3/positionRisk":
            body = [
                {
                    "symbol": "BTCUSDT",
                    "positionSide": "BOTH",
                    "positionAmt": "0" if crossing_fill else "-0.002",
                    "entryPrice": "58000",
                    "markPrice": "56000",
                }
            ]
        elif path == "/fapi/v1/income":
            kind = params["incomeType"]
            assert params["startTime"] == str(start)
            assert params["endTime"] == str(report.ms(now))
            amounts = {"REALIZED_PNL": "2", "COMMISSION": "-0.1", "FUNDING_FEE": "0.3"}
            body = [
                {
                    "symbol": "BTCUSDT",
                    "incomeType": kind,
                    "income": amounts[kind],
                    "asset": "USDT",
                    "time": boundary,
                    "tranId": 1,
                }
            ]
        else:
            assert path == "/fapi/v1/klines"
            body = []
            for opened in range(
                int(params["startTime"]), int(params["endTime"]), report.FOUR_HOUR_MS
            ):
                close = opened + report.FOUR_HOUR_MS
                price = (
                    "57000"
                    if close == boundary
                    else "59000"
                    if close < signal
                    else "58000"
                )
                if close == boundary + report.FOUR_HOUR_MS:
                    price = "60000"
                body.append([opened, price, price, price, price, "1", close - 1])
        return httpx.Response(200, json=body)

    upbit = (
        [
            {
                "symbol": "KRW-BTC",
                "quantity": "0.005",
                "currency": "KRW",
                "mark": None,
                "mark_source": None,
                "mark_asof": None,
            }
        ],
        now,
        [],
        account,
    )
    client = ReadinessClient(
        "fixture-key", "fixture-secret", transport=httpx.MockTransport(respond)
    )
    try:
        result = await report.build_report(
            client,
            events,
            upbit,
            now,
            report.DEFAULT_DROP,
            (Decimal("80000000"), now, "stored"),
            upbit_account=account,
            clock=lambda: observed,
        )
    finally:
        await client.aclose()

    assert result["entry"]["quantity_mismatch"]
    assert result["entry"]["trend_signal"]["side"] == "SELL"
    if crossing_fill:
        assert result["position"]["observed_at"] == observed.isoformat()
        assert result["position"]["quantity_mismatch"] is None
        assert result["pnl"]["position_income_alignment"] == "fill_during_collection"
        assert result["pnl"]["net_usdt"] is None
        return
    assert result["position"]["quantity_mismatch"]
    assert result["pnl"]["net_usdt"] == Decimal("6.2")
    assert result["pnl"]["funding_cost_usdt"] == Decimal("-0.3")
    missing = result["evaluations"]["missing"]
    assert {
        "time": report.utc(boundary),
        "four_hour_close": True,
        "coverage": "unverified",
    } in missing
    assert {
        "time": "2026-12-04T00:15:00+00:00",
        "four_hour_close": False,
        "coverage": "unverified",
    } in missing
    assert [r["missing_input"] for r in result["evaluations"]["incomplete_exits"]] == [
        "reason_not_recorded",
        "4h_klines",
    ]
    scenarios = result["hypothetical"]["scenarios"]
    assert all(row["hypothetical"] for row in scenarios)
    assert scenarios[1]["exit_time"] == report.utc(boundary)
    assert scenarios[2]["exit_price_4h_close"] == Decimal("60000")
    assert scenarios[0]["net_usdt"] is None
    assert result["exposure"]["upbit_account"] == account
    assert result["exposure"]["net_btc"] == Decimal("0.003")
    assert result["exposure"]["net_krw_at_upbit_mark"] == Decimal("240000")
    assert json.loads(json.dumps(result, default=str))["pnl"]["net_usdt"] == "6.200"
    assert "## 가정 시나리오" in report.markdown(result)


def test_p4_reconcile_static_read_boundary():
    tree = ast.parse(Path(report.__file__).read_text())
    endpoint_calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "request"
    ]
    assert endpoint_calls
    signed = set()
    for call in endpoint_calls:
        assert ast.unparse(call.func) == "client.request"
        assert {kw.arg for kw in call.keywords} <= {"fields", "signed"}
        assert isinstance(call.args[0], ast.Constant)
        if not any(kw.arg == "signed" for kw in call.keywords):
            signed.add(call.args[0].value)
        else:
            assert (
                next(kw.value.value for kw in call.keywords if kw.arg == "signed")
                is False
            )
            assert call.args[0].value in {"/fapi/v1/klines", "/fapi/v1/premiumIndex"}
    assert signed == {"/fapi/v1/userTrades", "/fapi/v1/income", "/fapi/v3/positionRisk"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not {"executor", "runner", "receipts", "journal"} & set(
                (node.module or "").split(".")
            )
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            assert not any(
                word in name
                for word in ("cancel", "submit", "leverage", "margin", "place_order")
            )


def test_p4_reconcile_counterfactual_funding_scales_only_after_exit():
    close = report.ms(datetime(2026, 12, 4, tzinfo=UTC))
    frame = report.FOUR_HOUR_MS
    past = close - report.SEAL_LOOKBACK_DAYS * report.DAY_MS
    bars = tuple(
        report.TrendBar4h(
            stamp - frame, stamp, price, price, price, price, 1.0, False, str(price)
        )
        for stamp, price in [(past, 110.0), (close, 90.0)]
    )
    hold, half, invalidation = report.replay(
        bars,
        qty=Decimal("2"),
        entry=Decimal("100"),
        mark=Decimal("80"),
        start=close - 1,
        end=close + 1,
        drop=close - 1,
        funding=[(close, Decimal("2")), (close + 1, Decimal("-1"))],
        funding_verified=True,
    )
    assert hold["funding_cashflow_usdt"] == Decimal("1")
    assert half["funding_cashflow_usdt"] == Decimal("1.5")
    assert half["fee_cost_usdt"] == Decimal("0.145")
    assert half["net_usdt"] == Decimal("31.355")
    assert invalidation["exit_time"] is None


def test_p4_reconcile_income_or_incomplete_attempt_cannot_cover_close():
    start = datetime(2026, 12, 4, tzinfo=UTC)
    next_close = start + timedelta(hours=4)
    events = {
        "income:one": {"through": start.isoformat(), "net_cost": "0"},
        "assessment:one:BTCUSDT": {
            "symbol": "BTCUSDT",
            "time": next_close.isoformat(),
            "reason": "exit_assessment_incomplete",
        },
    }
    result = report.assessment_gaps(
        events, report.ms(start), report.ms(next_close + timedelta(minutes=15))
    )
    assert [
        (r["time"], r["coverage"]) for r in result["missing"] if r["four_hour_close"]
    ] == [
        (start.isoformat(), "unverified"),
        (next_close.isoformat(), "incomplete"),
    ]


def test_p4_reconcile_only_linked_full_exit_ends_evaluation_window():
    entry = SimpleNamespace(
        live_qty=Decimal("0.002"),
        claim_key=report.ENTRY_KEY,
        live_update_time=100,
        symbol=report.SYMBOL,
    )
    partial = SimpleNamespace(
        is_exit=True,
        entry_key=entry.claim_key,
        live_qty=Decimal("0.001"),
        live_update_time=200,
        side="BUY",
        symbol=report.SYMBOL,
    )
    last = SimpleNamespace(**{**vars(partial), "live_update_time": 300})
    unrelated = SimpleNamespace(**{**vars(last), "entry_key": "other"})
    assert report.evaluation_end(entry, [partial, unrelated], 400) == 400
    assert report.evaluation_end(entry, [last, partial], 400) == 300


def test_p4_reconcile_upbit_lookup_binds_intended_account():
    account = "upbit:upbit:" + "a" * 64
    previous = "upbit:upbit:" + "b" * 64
    upbit = ([], datetime(2026, 12, 4, tzinfo=UTC), [], previous)
    assert "s.account = :account" in str(report.UPBIT)
    result = report.exposure(
        upbit, Decimal("-0.001"), Decimal("59000"), account=account
    )
    assert result["upbit_account"] == account
    assert result["upbit_btc"] is None
    assert result["net_btc"] is None
