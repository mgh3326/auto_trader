"""Read-only BTCUSDT P4 reconciliation. Run as a module from the repository root."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.services.account_value.identity import valid_account_market
from app.services.brokers.binance.trend.constants import SEAL_LOOKBACK_DAYS
from app.services.brokers.binance.trend.strategy import (
    DAY_MS,
    FOUR_HOUR_MS,
    TrendBar4h,
    momentum_sign,
)
from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import (
    action_from_events,
    actions_from_events,
    read_p4_events,
)
from app.services.brokers.binance.usdm_live_pilot.config import PilotSettings
from app.services.brokers.binance.usdm_live_pilot.readiness import (
    ReadinessClient,
    ReadinessError,
)

SYMBOL = "BTCUSDT"
ENTRY_KEY = "p4-18413d528b799c9055c515e4eb9169"
SLOT_MS = 15 * 60 * 1000
TAKER = Decimal("0.0005")
ZERO = Decimal(0)
DEFAULT_DROP = datetime(2026, 12, 3, 23, 59, 59, 999000, tzinfo=UTC)
UPBIT = text("""
    SELECT s.holdings, s.observed_at, s.reasons, s.account
    FROM review.candidate_scoring_holdings AS s
    JOIN review.candidate_scoring_holdings_publications AS p ON p.snapshot_id = s.id
    WHERE s.broker = 'upbit' AND s.market = 'crypto' AND s.account = :account
      AND s.observed_at <= :now AND p.published_at <= :now
    ORDER BY s.observed_at DESC, s.id DESC
    LIMIT 1
""")

# Scoring snapshots deliberately omit marks. Value the net BTC at a stored close.
UPBIT_MARKS = text("""
    WITH instrument AS (
        SELECT id FROM public.crypto_instruments
        WHERE venue = 'upbit' AND product = 'spot' AND venue_symbol = 'KRW-BTC'
    ), minute_close AS (
        SELECT close, time + interval '1 minute' AS asof, 'crypto_candles_1m:' || source AS source
        FROM public.crypto_candles_1m JOIN instrument ON instrument.id = instrument_id
        WHERE is_closed AND time <= CAST(:now AS timestamptz) - interval '1 minute'
        ORDER BY time DESC LIMIT 1
    ), daily_close AS (
        SELECT close, time + interval '1 day' AS asof, 'crypto_candles_1d:' || source AS source
        FROM public.crypto_candles_1d JOIN instrument ON instrument.id = instrument_id
        WHERE is_closed AND time <= CAST(:now AS timestamptz) - interval '1 day'
        ORDER BY time DESC LIMIT 1
    )
    SELECT * FROM (SELECT * FROM minute_close UNION ALL SELECT * FROM daily_close) AS closes
    ORDER BY asof DESC, source LIMIT 1
""")


def number(value) -> Decimal:
    parsed = Decimal(str(value))
    if not parsed.is_finite():
        raise ValueError("nonfinite_amount")
    return parsed


def ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def utc(value: int) -> str:
    return datetime.fromtimestamp(value / 1000, UTC).isoformat()


def rows(body, limit: int | None = None) -> list:
    if not isinstance(body, list) or (limit is not None and len(body) >= limit):
        raise ValueError("incomplete_response")
    return body


async def entry_trades(client: ReadinessClient, order_id: int) -> dict:
    trades = rows(
        await client.request(
            "/fapi/v1/userTrades",
            fields={"symbol": SYMBOL, "orderId": str(order_id), "limit": "1000"},
        ),
        1000,
    )
    if (
        not trades
        or any(
            row["orderId"] != order_id
            or row["symbol"] != SYMBOL
            or row["side"] != "SELL"
            for row in trades
        )
        or len({row["id"] for row in trades}) != len(trades)
    ):
        raise ValueError("entry_trades_unverified")
    if any(number(row["qty"]) <= 0 or number(row["price"]) <= 0 for row in trades):
        raise ValueError("entry_trade_amount_invalid")
    qty = sum((number(row["qty"]) for row in trades), ZERO)
    fees: dict[str, Decimal] = {}
    for row in trades:
        asset = row["commissionAsset"]
        fees[asset] = fees.get(asset, ZERO) + number(row["commission"])
    return {
        "source": "/fapi/v1/userTrades",
        "order_id": order_id,
        "qty": qty,
        "avg_price": sum((number(r["price"]) * number(r["qty"]) for r in trades), ZERO)
        / qty,
        "fees_by_asset": fees,
        "first_fill": utc(min(row["time"] for row in trades)),
        "last_fill": utc(max(row["time"] for row in trades)),
    }


async def income(client: ReadinessClient, start: int, end: int) -> dict:
    totals = {}
    funding = []
    other_asset_rows = []
    for kind in ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE"):
        total = ZERO
        seen = set()
        left = start
        while left <= end:
            right = min(end, left + 7 * DAY_MS - 1)
            for row in rows(
                await client.request(
                    "/fapi/v1/income",
                    fields={
                        "symbol": SYMBOL,
                        "incomeType": kind,
                        "startTime": str(left),
                        "endTime": str(right),
                        "limit": "1000",
                    },
                ),
                1000,
            ):
                when = row["time"]
                if (
                    row["symbol"] != SYMBOL
                    or row["incomeType"] != kind
                    or not left <= when <= right
                    or row["tranId"] in seen
                ):
                    raise ValueError("income_identity_invalid")
                seen.add(row["tranId"])
                amount = number(row["income"])
                if row["asset"] != "USDT":
                    other_asset_rows.append(
                        {
                            "time": utc(when),
                            "kind": kind,
                            "asset": row["asset"],
                            "cashflow": amount,
                        }
                    )
                    continue
                total += amount
                if kind == "FUNDING_FEE":
                    funding.append((when, amount))
            left = right + 1
        totals[kind] = total
    return {
        "source": "/fapi/v1/income",
        "scope": "BTCUSDT account cashflows",
        "since": utc(start),
        "through": utc(end),
        "cashflows_usdt": totals,
        "other_asset_rows": other_asset_rows,
        "funding": sorted(funding),
    }


async def close_bars(client: ReadinessClient, signal: int, end: int) -> tuple:
    bars = []
    first = signal - SEAL_LOOKBACK_DAYS * DAY_MS - FOUR_HOUR_MS
    last = end // FOUR_HOUR_MS * FOUR_HOUR_MS
    while first < last:
        boundary = min(last, first + 499 * FOUR_HOUR_MS)
        for row in rows(
            await client.request(
                "/fapi/v1/klines",
                signed=False,
                fields={
                    "symbol": SYMBOL,
                    "interval": "4h",
                    "startTime": str(first),
                    "endTime": str(boundary - 1),
                    "limit": "499",
                },
            )
        ):
            opened, closed = row[0], row[6] + 1
            if not first <= opened < boundary or closed != opened + FOUR_HOUR_MS:
                raise ValueError("kline_boundary_invalid")
            bars.append(
                TrendBar4h(opened, closed, *map(float, row[1:6]), False, str(row[4]))
            )
        first = boundary
    if len({bar.close_ts for bar in bars}) != len(bars):
        raise ValueError("duplicate_kline")
    return tuple(sorted(bars, key=lambda bar: bar.close_ts))


def evaluation_end(entry, actions: list, cutoff: int) -> int:
    remaining = entry.live_qty
    for action in sorted(actions, key=lambda item: item.live_update_time):
        when = action.live_update_time
        if not (
            action.is_exit
            and action.entry_key == entry.claim_key
            and action.side == "BUY"
            and action.symbol == entry.symbol
            and entry.live_update_time <= when <= cutoff
        ):
            continue
        remaining -= action.live_qty
        if remaining == 0:
            return when
        if remaining < 0:
            raise ValueError("linked_exit_quantity_exceeds_entry")
    return cutoff


def assessment_gaps(events: dict, start: int, end: int) -> dict:
    incomplete_slots = set()
    incomplete = []
    for key, event in events.items():
        if not (
            key.startswith("assessment:")
            and event.get("symbol") == SYMBOL
            and event.get("reason") == "exit_assessment_incomplete"
        ):
            continue
        when = ms(datetime.fromisoformat(event["time"]))
        if not start <= when <= end:
            continue
        incomplete_slots.add(when // SLOT_MS * SLOT_MS)
        incomplete.append(
            {
                "time": utc(when),
                "missing_input": event.get("missing_input") or "reason_not_recorded",
            }
        )
    first = (start + SLOT_MS - 1) // SLOT_MS * SLOT_MS
    return {
        "source": "review.binance_usdm_pilot_events",
        "through": utc(end),
        "coverage_note": "BTCUSDT completion is unverified unless the journal establishes "
        "the decision outcome. Account-level income records cashflows only.",
        "missing": [
            {
                "time": utc(slot),
                "four_hour_close": slot % FOUR_HOUR_MS == 0,
                "coverage": "incomplete" if slot in incomplete_slots else "unverified",
            }
            for slot in range(first, end // SLOT_MS * SLOT_MS, SLOT_MS)
        ],
        "incomplete_exits": sorted(incomplete, key=lambda row: row["time"]),
    }


def replay(
    bars: tuple,
    *,
    qty: Decimal,
    entry: Decimal,
    mark: Decimal,
    start: int,
    end: int,
    drop: int,
    funding: list,
    funding_verified: bool,
) -> list:
    closes = {bar.close_ts: number(bar.close_text) for bar in bars}
    first_close = (start // FOUR_HOUR_MS + 1) * FOUR_HOUR_MS
    timeline = range(first_close, end + 1, FOUR_HOUR_MS)
    half_at = max(first_close, (drop // FOUR_HOUR_MS + 1) * FOUR_HOUR_MS)
    flip_at = None
    flip_known = True
    for close in timeline:
        if close not in closes or close - SEAL_LOOKBACK_DAYS * DAY_MS not in closes:
            flip_known = False
            break
        if (
            momentum_sign(bars, decision_ts=close, lookback_days=SEAL_LOOKBACK_DAYS)
            == "BUY"
        ):
            flip_at = close
            break

    scenarios = (
        ("hold", None, ZERO, True),
        (
            "close_half_after_drop",
            half_at if half_at <= end else None,
            Decimal("0.5"),
            half_at > end or half_at in closes,
        ),
        ("trend_invalidation", flip_at, Decimal(1), flip_known),
    )
    result = []
    for name, exit_at, fraction, known in scenarios:
        row = {
            "scenario": name,
            "hypothetical": True,
            "exit_time": None,
            "taker_rate": TAKER,
            "status": "evaluated",
        }
        if not known:
            row["status"] = "missing_4h_evidence"
            result.append(row)
            continue
        closed = qty * fraction if exit_at is not None else ZERO
        remaining = qty - closed
        exit_price = closes[exit_at] if exit_at is not None else ZERO
        realized = closed * (entry - exit_price)
        unrealized = remaining * (entry - mark)
        fee_cost = TAKER * (qty * entry + closed * exit_price)
        # Funding stamped at the close belongs to the position immediately before it.
        cashflow = (
            sum(
                (
                    amount
                    * (remaining / qty if exit_at is not None and when > exit_at else 1)
                    for when, amount in funding
                ),
                ZERO,
            )
            if funding_verified
            else None
        )
        result.append(
            {
                **row,
                "exit_time": utc(exit_at) if exit_at is not None else None,
                "exit_price_4h_close": exit_price if exit_at is not None else None,
                "closed_btc": closed,
                "remaining_btc": remaining,
                "realized_usdt": realized,
                "unrealized_usdt": unrealized,
                "fee_cost_usdt": fee_cost,
                "funding_cashflow_usdt": cashflow,
                "net_usdt": None
                if cashflow is None
                else realized + unrealized - fee_cost + cashflow,
            }
        )
    return result


def exposure(
    upbit, broker_qty: Decimal, mark: Decimal, upbit_mark=None, *, account=None
) -> dict:
    result = {
        "upbit_source": "review.candidate_scoring_holdings",
        "upbit_account": account,
        "upbit_observed_at": None,
        "upbit_btc": None,
        "upbit_btc_krw_mark": None,
        "p4_btc": broker_qty,
        "p4_btc_usdt_mark": mark,
        "net_btc": None,
        "net_krw_at_upbit_mark": None,
        "net_usdt_at_p4_mark": None,
        "excluded": ["Binance spot", "Binance demo"],
    }
    if account is None or upbit is None or upbit[3] != account:
        return result
    holdings, observed_at, reasons, _ = upbit
    result.update(upbit_observed_at=observed_at.isoformat(), upbit_reasons=reasons)
    if any(not reason.startswith("mark_unknown:") for reason in reasons):
        return result
    (holding,) = [h for h in holdings if h["symbol"] == "KRW-BTC"] or [None]
    qty = number(holding["quantity"]) if holding else ZERO
    net = broker_qty + qty
    result.update(upbit_btc=qty, net_btc=net, net_usdt_at_p4_mark=net * mark)
    if upbit_mark is not None:
        price, asof, source = upbit_mark
        krw = number(price)
        result.update(
            upbit_btc_krw_mark=krw,
            net_krw_at_upbit_mark=net * krw,
            upbit_mark_source=source,
            upbit_mark_asof=asof.isoformat(),
        )
    elif holding and holding["currency"] == "KRW" and holding["mark"] is not None:
        krw = number(holding["mark"])
        result.update(
            upbit_btc_krw_mark=krw,
            net_krw_at_upbit_mark=net * krw,
            upbit_mark_source=holding["mark_source"],
            upbit_mark_asof=holding["mark_asof"],
        )
    return result


async def position_window_status(client: ReadinessClient, start: int, end: int) -> str:
    if not start <= end < start + 7 * DAY_MS:
        return "fill_window_unverified"
    try:
        trades = rows(
            await client.request(
                "/fapi/v1/userTrades",
                fields={
                    "symbol": SYMBOL,
                    "startTime": str(start),
                    "endTime": str(end),
                    "limit": "1000",
                },
            ),
            1000,
        )
        if any(
            row["symbol"] != SYMBOL or not start <= row["time"] <= end for row in trades
        ):
            return "fill_window_unverified"
    except (ReadinessError, ValueError, KeyError, TypeError):
        return "fill_window_unverified"
    return "fill_during_collection" if trades else "no_fills_during_collection"


async def build_report(
    client: ReadinessClient,
    events: dict,
    upbit,
    now: datetime,
    drop: datetime,
    upbit_mark=None,
    *,
    upbit_account: str | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict:
    claim = events[f"claim:{ENTRY_KEY}"]
    outcome = events[f"outcome:{ENTRY_KEY}"]
    action = action_from_events(claim, outcome)
    if (
        action is None
        or action.symbol != SYMBOL
        or action.side != "SELL"
        or action.is_exit
    ):
        raise ValueError("entry_journal_evidence_invalid")
    trades = await entry_trades(client, action.live_order_id)
    start = ms(datetime.fromisoformat(trades["first_fill"]))
    end = ms(now)
    prefix = f"entry:{SYMBOL}:"
    if not action.signal_id.startswith(prefix) or start > end:
        raise ValueError("entry_signal_or_time_invalid")
    signal = int(action.signal_id.removeprefix(prefix))
    if signal % FOUR_HOUR_MS or signal > start:
        raise ValueError("entry_signal_time_invalid")
    bars = await close_bars(client, signal, end)
    closes = {bar.close_ts: number(bar.close_text) for bar in bars}
    positions = [
        row
        for row in rows(
            await client.request("/fapi/v3/positionRisk", fields={"symbol": SYMBOL})
        )
        if row["symbol"] == SYMBOL
    ]
    if positions:
        (position,) = positions
        if position["positionSide"] != "BOTH":
            raise ValueError("position_identity_invalid")
        qty = number(position["positionAmt"])
        entry_price = number(position["entryPrice"])
        mark = number(position["markPrice"])
        mark_source = "/fapi/v3/positionRisk"
    else:
        qty = entry_price = ZERO
        quote = await client.request(
            "/fapi/v1/premiumIndex", fields={"symbol": SYMBOL}, signed=False
        )
        if quote["symbol"] != SYMBOL:
            raise ValueError("mark_identity_invalid")
        mark = number(quote["markPrice"])
        mark_source = "/fapi/v1/premiumIndex"

    observed = clock()
    if mark <= 0 or (qty and entry_price <= 0):
        raise ValueError("position_price_invalid")

    btc_actions = [a for a in actions_from_events(events) if a.symbol == SYMBOL]
    journal_qty = sum(
        (a.live_qty if a.side == "BUY" else -a.live_qty for a in btc_actions), ZERO
    )
    pnl = await income(client, start, end)
    alignment = await position_window_status(client, end, ms(observed))
    aligned = alignment == "no_fills_during_collection"
    cashflows = pnl["cashflows_usdt"]
    fee_cost = -cashflows["COMMISSION"]
    funding_cost = -cashflows["FUNDING_FEE"]
    unrealized = qty * (mark - entry_price)
    net = cashflows["REALIZED_PNL"] + unrealized - fee_cost - funding_cost
    return {
        "asof": now.isoformat(),
        "entry": {
            "claim_source": "review.binance_usdm_pilot_events",
            "claim": claim,
            "query_order_evidence": outcome,
            "broker_trades": trades,
            "quantity_mismatch": action.live_qty != trades["qty"],
            "average_price_difference_usdt": trades["avg_price"]
            - action.live_avg_price,
            "trend_signal": {
                "source": "/fapi/v1/klines, TREND momentum_sign",
                "lookback_days": SEAL_LOOKBACK_DAYS,
                "side": momentum_sign(
                    bars, decision_ts=signal, lookback_days=SEAL_LOOKBACK_DAYS
                ),
                "bar_close_time": utc(signal),
                "bar_close_price": closes.get(signal),
                "lookback_close_price": closes.get(
                    signal - SEAL_LOOKBACK_DAYS * DAY_MS
                ),
            },
        },
        "position": {
            "source": "/fapi/v3/positionRisk",
            "mark_source": mark_source,
            "broker_qty_btc": qty,
            "journal_proven_qty_btc": journal_qty,
            "observed_at": observed.isoformat(),
            "quantity_mismatch": qty != journal_qty if aligned else None,
            "entry_price_usdt": entry_price,
            "mark_usdt": mark,
        },
        "pnl": {
            **pnl,
            "unrealized_source": "signed positionRisk quantity × (mark − entry price)",
            "unrealized_usdt": unrealized,
            "commission_cost_usdt": fee_cost,
            "funding_cost_usdt": funding_cost,
            "net_usdt": net if aligned and not pnl["other_asset_rows"] else None,
            "position_income_alignment": alignment,
            "sign_convention": "net = realized + unrealized − commission_cost − funding_cost; "
            "costs are negative broker cashflows, so a funding credit reduces cost",
        },
        "evaluations": assessment_gaps(
            events, start, evaluation_end(action, btc_actions, end)
        ),
        "hypothetical": {
            "drop_cutoff": drop.isoformat(),
            "source": "closed Binance 4h klines, current mark and actual income funding cashflows",
            "funding_assumption": "Actual BTCUSDT funding scaled by remaining fraction "
            "under each scenario, with funding at the exit timestamp applied before the exit",
            "scenarios": replay(
                bars,
                qty=trades["qty"],
                entry=trades["avg_price"],
                mark=mark,
                start=start,
                end=end,
                drop=ms(drop),
                funding=pnl["funding"],
                funding_verified=(
                    aligned
                    and qty == journal_qty == -trades["qty"]
                    and len(btc_actions) == 1
                    and not any(
                        r["kind"] == "FUNDING_FEE" for r in pnl["other_asset_rows"]
                    )
                ),
            ),
        },
        "exposure": exposure(upbit, qty, mark, upbit_mark, account=upbit_account),
    }


def markdown(report: dict) -> str:
    titles = {
        "entry": "진입 증거",
        "position": "현재 포지션",
        "pnl": "손익",
        "evaluations": "평가 누락",
        "hypothetical": "가정 시나리오",
        "exposure": "합산 BTC 노출",
    }
    sections = [f"# P4 BTCUSDT 대사\n\n기준 시각 {report['asof']}"]
    position, pnl, combined = (report[key] for key in ("position", "pnl", "exposure"))
    status = {True: "불일치", False: "일치", None: "확인 불가"}[
        position["quantity_mismatch"]
    ]
    sections.append(
        "| 항목 | 값 |\n| --- | --- |\n"
        f"| 브로커 포지션 | {position['broker_qty_btc']} BTC |\n"
        f"| 저널 대사 ({status}) | {position['journal_proven_qty_btc']} BTC |\n"
        f"| 수수료·펀딩 반영 순손익 | {pnl['net_usdt']} USDT |\n"
        f"| Upbit 합산 노출 | {combined['net_btc']} BTC |"
    )
    for key, title in titles.items():
        body = json.dumps(report[key], default=str, ensure_ascii=False, indent=2)
        sections.append(f"## {title}\n\n```json\n{body}\n```")
    return "\n\n".join(sections) + "\n"


async def collect(drop: datetime, upbit_account: str | None) -> dict:
    settings = PilotSettings()
    if settings.database_url is None:
        raise ValueError("DATABASE_URL_missing")
    now = datetime.now(UTC)
    engine = create_async_engine(
        settings.database_url.get_secret_value(),
        execution_options={
            "postgresql_readonly": True,
            "isolation_level": "SERIALIZABLE",
        },
    )
    try:
        async with AsyncSession(engine) as session:
            events = await read_p4_events(session, settings.fingerprint)
            upbit = None
            if upbit_account is not None:
                upbit = (
                    await session.execute(UPBIT, {"now": now, "account": upbit_account})
                ).one_or_none()
            upbit_mark = (
                await session.execute(UPBIT_MARKS, {"now": now})
            ).one_or_none()
    finally:
        await engine.dispose()
    client = ReadinessClient(
        settings.key.get_secret_value(), settings.secret.get_secret_value()
    )
    try:
        await client.check(
            expected_fingerprint=settings.fingerprint, require_available=False
        )
        return await build_report(
            client, events, upbit, now, drop, upbit_mark, upbit_account=upbit_account
        )
    finally:
        await client.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, required=True, help="Output stem for .md and .json"
    )
    parser.add_argument(
        "--drop-at",
        type=datetime.fromisoformat,
        default=DEFAULT_DROP,
        help="Observed drop timestamp with UTC offset; default ends Dec 3 UTC",
    )
    parser.add_argument(
        "--upbit-account",
        help="Opaque upbit:upbit:<fingerprint> account series to combine",
    )
    args = parser.parse_args()
    if args.upbit_account is not None and (
        not valid_account_market(args.upbit_account, "crypto")
        or args.upbit_account.endswith(":identity_unknown")
    ):
        parser.error("--upbit-account requires an opaque Upbit account fingerprint")
    if args.drop_at.utcoffset() is None:
        parser.error("--drop-at requires a UTC offset")
    try:
        report = asyncio.run(collect(args.drop_at, args.upbit_account))
    except Exception as exc:
        # Configuration/transport errors can carry credentials or signed query strings.
        raise SystemExit(f"P4 report unavailable ({type(exc).__name__})") from None
    args.output.with_suffix(".md").write_text(markdown(report), encoding="utf-8")
    args.output.with_suffix(".json").write_text(
        json.dumps(report, default=str, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
