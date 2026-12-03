#!/usr/bin/env python3
"""Read-only evidence report for one TREND-TSMOM-v1 round (hk 7270).

Traces one round end to end from the stored state: signal -> entry leg ->
holding -> exit leg -> realized P&L. Trade price, mark price, funding and fees
are reported as separate fields, and funding is cross-checked against the
Binance public archive funding history (hk 7259) when ``--archive-root`` is
given.

Read-only by construction: the database session runs ``SET TRANSACTION READ
ONLY`` and issues only SELECTs; the archive reader is file-only. Nothing is
written anywhere; the report goes to stdout. Dry evidence fields that the
stored data cannot prove are listed under ``pending`` with the reason, never
filled with zero.

Exit codes: 0 report printed, 1 round not found or read failed, 2 usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.ext.asyncio import (
    async_sessionmaker,  # noqa: E402
    create_async_engine,  # noqa: E402
)

from app.models.binance_trend import (  # noqa: E402
    BinanceTrendIntent,
    BinanceTrendSignal,
)
from app.models.binance_usdm_income import BinanceUsdmIncome  # noqa: E402
from app.services.brokers.binance.usdm_income import (  # noqa: E402
    HoldingWindow,
    attribute_stored,
)

EXIT_OK = 0
EXIT_NOT_FOUND = 1
EXIT_USAGE = 2

ENTRY_ROLE = "entry"
EXIT_ROLE = "exit"
FUNDING_TYPE = "FUNDING_FEE"
COMMISSION_TYPE = "COMMISSION"
REALIZED_TYPE = "REALIZED_PNL"
MARK_BAR = dt.timedelta(hours=1)
UTC = dt.UTC


@dataclass(frozen=True)
class SignalRow:
    signal_key: str
    symbol: str
    side: str
    state: str
    entry_qty: Decimal
    entry_price: Decimal | None
    entered_at: dt.datetime | None
    closed_qty: Decimal
    exit_reason: str | None
    exit_at: dt.datetime | None
    realized_pnl_usdt: Decimal
    fees_usdt: Decimal


@dataclass(frozen=True)
class IntentRow:
    client_order_id: str
    leg_key: str
    side: str
    qty: Decimal
    reduce_only: bool
    state: str
    broker_status: str | None
    executed_qty: Decimal
    avg_price: Decimal | None


@dataclass(frozen=True)
class IncomeRow:
    income_type: str
    income: Decimal
    asset: str
    income_time: dt.datetime
    tran_id: str


@dataclass(frozen=True)
class FundingSettlement:
    calc_time: dt.datetime
    rate: Decimal


@dataclass(frozen=True)
class MarkBar:
    """One 1h mark-price kline; ``open_price`` is the mark at ``open_time``."""

    open_time: dt.datetime
    open_price: Decimal


@dataclass(frozen=True)
class ArchiveEvidence:
    funding: tuple[FundingSettlement, ...]
    marks: tuple[MarkBar, ...]
    requested_end: dt.datetime | None = None


class RoundNotFound(LookupError):
    """No stored signal matches the requested key (or no signal exists)."""


def fmt(value: Decimal | None) -> str | None:
    """Exact decimal text without exponent; ``None`` stays ``None``."""
    if value is None:
        return None
    return format(value, "f")


def _iso(value: dt.datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def round_status(signal: SignalRow) -> str:
    if signal.state == "closed":
        return "closed"
    if signal.state == "holding":
        return "open"
    if signal.state == "uncertain":
        return "uncertain"
    if signal.state == "entry_reserved":
        return "entry_pending"
    return "not_entered"


def mark_at(
    marks: dict[dt.datetime, Decimal] | None, when: dt.datetime | None
) -> tuple[Decimal | None, str | None]:
    """Mark price at ``when``: the open of the 1h bar starting at its hour.

    Funding settles exactly on the hour (00/08/16 UTC), so the open of the
    bar starting at the settlement time is the mark at that instant. Using
    the bar's close would read the mark one hour late. Non-hour times (fills)
    use the open of the containing hour, an approximation flagged in the
    report. A reason says why no value was found; no zero is ever filled.
    """
    if marks is None:
        return None, "archive_not_given"
    if when is None:
        return None, "time_unknown"
    bar_open = when.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    price = marks.get(bar_open)
    if price is None:
        return None, "mark_bar_missing"
    return price, None


def _sum_by_asset(rows: Iterable[IncomeRow]) -> dict[str, str]:
    totals: dict[str, Decimal] = {}
    for row in rows:
        totals[row.asset] = totals.get(row.asset, Decimal(0)) + row.income
    return {asset: format(total, "f") for asset, total in sorted(totals.items())}


def _weighted_avg(intents: Sequence[IntentRow]) -> Decimal | None:
    filled = [i for i in intents if i.executed_qty > 0 and i.avg_price is not None]
    total_qty = sum((i.executed_qty for i in filled), Decimal(0))
    if total_qty == 0:
        return None
    notional = sum(
        (i.executed_qty * i.avg_price for i in filled if i.avg_price), Decimal(0)
    )
    return notional / total_qty


def _leg(
    intent: IntentRow,
    role: str,
    when: dt.datetime | None,
    marks: dict[dt.datetime, Decimal] | None,
) -> dict[str, Any]:
    mark, mark_reason = mark_at(marks, when)
    trade_reason = None
    if intent.executed_qty == 0:
        trade_reason = "no_fill"
    elif intent.avg_price is None:
        trade_reason = "avg_price_missing"
    return {
        "role": role,
        "client_order_id": intent.client_order_id,
        "leg_key": intent.leg_key,
        "side": intent.side,
        "qty": format(intent.qty, "f"),
        "executed_qty": format(intent.executed_qty, "f"),
        "state": intent.state,
        "broker_status": intent.broker_status,
        "trade_price": fmt(intent.avg_price),
        "trade_price_reason": trade_reason,
        "mark_price": fmt(mark),
        "mark_price_reason": mark_reason,
        "mark_time_basis": "entered_at_reservation"
        if role == ENTRY_ROLE
        else "exit_decision",
    }


FUNDING_INTERVAL = dt.timedelta(hours=8)


def funding_check(
    signal: SignalRow,
    funding_income: Sequence[IncomeRow],
    archive: ArchiveEvidence | None,
    marks: dict[dt.datetime, Decimal] | None,
) -> dict[str, Any]:
    if signal.entered_at is None:
        return {"status": "not_entered"}
    if archive is None:
        return {"status": "pending", "reason": "archive_not_given"}
    window_start = signal.entered_at
    window_end = signal.exit_at
    settlements = [
        s
        for s in archive.funding
        if s.calc_time >= window_start
        and (window_end is None or s.calc_time < window_end)
    ]
    archive_times = {s.calc_time for s in settlements}
    income_by_time: dict[dt.datetime, Decimal] = {}
    for row in funding_income:
        income_by_time[row.income_time] = (
            income_by_time.get(row.income_time, Decimal(0)) + row.income
        )
    income_times = set(income_by_time)

    # Coverage: a window of at least one funding interval must hold settlements.
    # Zero archive settlements (or broker rows the archive lacks) means the
    # archive does not cover the window, not that nothing was owed.
    effective_end = window_end or archive.requested_end
    if not settlements and income_times:
        return {"status": "pending", "reason": "archive_coverage_missing"}
    if not settlements and effective_end is not None:
        if effective_end - window_start >= FUNDING_INTERVAL:
            return {"status": "pending", "reason": "archive_coverage_missing"}
    if not settlements:
        return {"status": "no_settlements_in_window"}

    qty_reason: str | None = None
    if signal.closed_qty not in (Decimal(0), signal.entry_qty):
        qty_reason = "partial_exit_timing_unknown"
    sign = Decimal(1) if signal.side == "BUY" else Decimal(-1)

    per_settlement: list[dict[str, Any]] = []
    expected_count = 0
    expected_matched = Decimal(0)
    income_matched = Decimal(0)
    for settlement in settlements:
        mark, mark_reason = mark_at(marks, settlement.calc_time)
        expected: Decimal | None = None
        reason = qty_reason or mark_reason
        if reason is None and mark is not None:
            expected = -sign * signal.entry_qty * mark * settlement.rate
            expected_count += 1
        income = income_by_time.get(settlement.calc_time)
        diff: Decimal | None = None
        if expected is not None and income is not None:
            diff = income - expected
            expected_matched += expected
            income_matched += income
        per_settlement.append(
            {
                "calc_time": _iso(settlement.calc_time),
                "rate": format(settlement.rate, "f"),
                "mark_price": fmt(mark),
                "qty": format(signal.entry_qty, "f") if qty_reason is None else None,
                "expected_income": fmt(expected),
                "broker_income": fmt(income),
                "diff": fmt(diff),
                "reason": reason,
            }
        )
    if expected_count == len(settlements) and not (archive_times ^ income_times):
        status = "ok"
    else:
        status = "partial"
    return {
        "status": status,
        "archive_settlements": len(archive_times),
        "broker_funding_events": len(income_times),
        "missing_in_broker": [_iso(t) for t in sorted(archive_times - income_times)],
        "extra_in_broker": [_iso(t) for t in sorted(income_times - archive_times)],
        "expected_matched_total": format(expected_matched, "f"),
        "broker_matched_total": format(income_matched, "f"),
        "diff_total": format(income_matched - expected_matched, "f")
        if expected_count
        else None,
        "per_settlement": per_settlement,
    }


def pending_fields(
    status: str,
    intents: Sequence[IntentRow],
    income: Sequence[IncomeRow],
    archive: ArchiveEvidence | None,
    cross_check: dict[str, Any],
    legs: Sequence[dict[str, Any]],
) -> list[dict[str, str]]:
    pending: list[dict[str, str]] = [
        {
            "field": "fill_timestamps",
            "reason": "체결 시각은 저장되지 않음: entered_at은 예약 시각, exit_at은 청산 결정 시각이며 "
            "마크가 시각은 이 근사를 쓴다.",
        }
    ]
    if status == "open":
        pending.append(
            {"field": "exit_fill", "reason": "보유 중: 청산 체결이 아직 없음"}
        )
    if status == "uncertain":
        pending.append(
            {"field": "exit_fill", "reason": "불확실 상태: 주문 결과 확인 필요"}
        )
    if archive is None:
        pending.append({"field": "mark_price", "reason": "--archive-root 없음"})
    else:
        mark_missing = any(leg["mark_price_reason"] for leg in legs) or any(
            row.get("reason") == "mark_bar_missing"
            for row in cross_check.get("per_settlement", [])
        )
        if mark_missing:
            pending.append(
                {"field": "mark_price", "reason": "마크 봉 결측: 해당 값은 보류"}
            )
    if cross_check.get("status") not in {"ok", "not_entered", None}:
        pending.append(
            {
                "field": "funding_cross_check",
                "reason": str(cross_check.get("reason") or cross_check.get("status")),
            }
        )
    types = {row.income_type for row in income}
    if status != "not_entered" and COMMISSION_TYPE not in types:
        pending.append({"field": "commission_broker", "reason": "COMMISSION 행 없음"})
    if status == "closed" and REALIZED_TYPE not in types:
        pending.append(
            {"field": "realized_pnl_broker", "reason": "REALIZED_PNL 행 없음"}
        )
    if status != "not_entered" and FUNDING_TYPE not in types:
        pending.append({"field": "funding_broker", "reason": "FUNDING_FEE 행 없음"})
    return pending


def build_report(
    signal: SignalRow,
    intents: Sequence[IntentRow],
    income: Sequence[IncomeRow],
    archive: ArchiveEvidence | None = None,
) -> dict[str, Any]:
    marks = (
        {m.open_time: m.open_price for m in archive.marks}
        if archive is not None
        else None
    )
    status = round_status(signal)
    entry_legs = [i for i in intents if not i.reduce_only]
    exit_legs = [i for i in intents if i.reduce_only]
    legs = [_leg(i, ENTRY_ROLE, signal.entered_at, marks) for i in entry_legs] + [
        _leg(i, EXIT_ROLE, signal.exit_at, marks) for i in exit_legs
    ]
    funding_rows = [r for r in income if r.income_type == FUNDING_TYPE]
    commission_rows = [r for r in income if r.income_type == COMMISSION_TYPE]
    realized_rows = [r for r in income if r.income_type == REALIZED_TYPE]
    exit_avg = _weighted_avg(exit_legs)
    cross_check = funding_check(signal, funding_rows, archive, marks)
    return {
        "schema": "trend-round-report/v2",
        "signal_key": signal.signal_key,
        "symbol": signal.symbol,
        "side": signal.side,
        "status": status,
        "round_closed": status == "closed",
        "times": {
            "entered_at": _iso(signal.entered_at),
            "entered_at_basis": "reservation_time_not_fill",
            "exit_at": _iso(signal.exit_at),
            "exit_at_basis": "exit_decision_not_fill",
            "exit_reason": signal.exit_reason,
        },
        "quantity": {
            "entry_qty": format(signal.entry_qty, "f"),
            "closed_qty": format(signal.closed_qty, "f"),
        },
        "price": {
            "entry_avg_price": fmt(signal.entry_price),
            "exit_avg_price": fmt(exit_avg),
        },
        "realized_pnl": {
            "price_only_state": format(signal.realized_pnl_usdt, "f"),
            "broker_realized_by_asset": _sum_by_asset(realized_rows)
            if realized_rows
            else None,
        },
        "fees": {
            "state_estimate_usdt": format(signal.fees_usdt, "f"),
            "state_estimate_basis": "taker_rate_estimate_not_broker",
            "broker_commission_by_asset": _sum_by_asset(commission_rows)
            if commission_rows
            else None,
        },
        "funding": {
            "broker_by_asset": _sum_by_asset(funding_rows) if funding_rows else None,
            "cross_check": cross_check,
        },
        "legs": legs,
        "pending": pending_fields(status, intents, income, archive, cross_check, legs),
    }


def _cell(value: Any) -> str:
    if value is None:
        return "pending"
    if isinstance(value, dict):
        return ", ".join(f"{k} {v}" for k, v in value.items()) or "0"
    return str(value)


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# TREND-TSMOM-v1 라운드 보고 — {report['signal_key']}",
        "",
        f"- 상태: `{report['status']}` (라운드 종료 여부: {report['round_closed']})",
        f"- 종목·방향: {report['symbol']} / {report['side']}",
        f"- 진입 시각(예약): {_cell(report['times']['entered_at'])}, 청산 결정 시각: "
        f"{_cell(report['times']['exit_at'])}",
        "",
        "## 가격·마크·펀딩·수수료 (별도 열)",
        "",
        "| 항목 | 값 | 출처 | 상태 |",
        "|---|---|---|---|",
        f"| 진입 수량 / 청산 수량 | {report['quantity']['entry_qty']} / {report['quantity']['closed_qty']} | state | |",
        f"| 거래 가격 — 진입 평균 | {_cell(report['price']['entry_avg_price'])} | state | |",
        f"| 거래 가격 — 청산 평균 | {_cell(report['price']['exit_avg_price'])} | intents | |",
        f"| 실현손익 — 가격차 | {report['realized_pnl']['price_only_state']} USDT | state (수수료·펀딩 제외) | |",
        f"| 실현손익 — 브로커 | {_cell(report['realized_pnl']['broker_realized_by_asset'])} | usdm_income | |",
        f"| 펀딩 — 브로커 | {_cell(report['funding']['broker_by_asset'])} | usdm_income | |",
        f"| 펀딩 — 아카이브 대조 차이 | {_cell(report['funding']['cross_check'].get('diff_total'))} | hk 7259 archive | |",
        f"| 수수료 — 상태 추정(테이커) | {report['fees']['state_estimate_usdt']} USDT | state | 추정 |",
        f"| 수수료 — 브로커 COMMISSION | {_cell(report['fees']['broker_commission_by_asset'])} | usdm_income | |",
        "",
        "## 주문 레그",
        "",
        "| 구분 | 주문 ID | 방향 | 수량 | 체결 | 거래 가격 | 마크가 | 상태 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for leg in report["legs"]:
        lines.append(
            f"| {leg['role']} | `{leg['client_order_id']}` | {leg['side']} | {leg['qty']} | "
            f"{leg['executed_qty']} | {_cell(leg['trade_price'])} | {_cell(leg['mark_price'])} | "
            f"{leg['state']} |"
        )
    if not report["legs"]:
        lines.append("| — | 주문 없음 | | | | | | |")
    lines += ["", "## 보류 필드 (저장 데이터로 증명되지 않음)", ""]
    for item in report["pending"]:
        lines.append(f"- `{item['field']}`: {item['reason']}")
    if not report["pending"]:
        lines.append("- 없음")
    return "\n".join(lines) + "\n"


def database_url(env_name: str) -> Any:
    try:
        url = make_url(os.environ[env_name])
        if (
            url.drivername not in ("postgresql", "postgresql+asyncpg")
            or not url.database
        ):
            raise ValueError
    except (KeyError, ValueError, SQLAlchemyError):
        raise ValueError(f"{env_name} must hold a PostgreSQL URL") from None
    return url.set(drivername="postgresql+asyncpg")


async def begin_read_only(session: Any) -> None:
    await session.execute(text("SET TRANSACTION READ ONLY"))
    await session.execute(text("SET LOCAL statement_timeout = '8s'"))


async def latest_signal_key(session: Any) -> str | None:
    stmt = (
        select(BinanceTrendSignal.signal_key)
        .where(BinanceTrendSignal.entered_at.is_not(None))
        .order_by(BinanceTrendSignal.entered_at.desc(), BinanceTrendSignal.signal_key)
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


def _claims_for_round(
    signal: SignalRow,
    windows: Sequence[HoldingWindow],
    rows: Sequence[tuple[str, str | None, Decimal, str, dt.datetime, str]],
) -> list[IncomeRow]:
    """Keep stored income rows that the windows proven *now* attribute to ``signal``.

    ``rows`` are ``(income_type, symbol, income, asset, income_time, tran_id)``.
    The stored ``signal_key``/``attribution`` columns are first-observation
    evidence only: a row collected before its window was proven is stored as
    ``no_window`` and never rewritten (append-only). Attribution is therefore
    re-derived with the collector's own rule (``attribute_stored``, latest
    ``entered_at`` wins on overlap) against every window of the same symbol.
    """
    claimed: list[IncomeRow] = []
    for income_type, symbol, income, asset, income_time, tran_id in rows:
        key, attribution = attribute_stored(symbol, income_time, windows)
        if attribution == "matched" and key == signal.signal_key:
            claimed.append(
                IncomeRow(
                    income_type=income_type,
                    income=income,
                    asset=asset,
                    income_time=income_time,
                    tran_id=tran_id,
                )
            )
    return claimed


async def fetch_round(
    session: Any, signal_key: str
) -> tuple[SignalRow, list[IntentRow]]:
    row = (
        await session.execute(
            select(BinanceTrendSignal).where(
                BinanceTrendSignal.signal_key == signal_key
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise RoundNotFound(signal_key)
    signal = SignalRow(
        signal_key=row.signal_key,
        symbol=row.symbol,
        side=row.side,
        state=row.state,
        entry_qty=row.entry_qty,
        entry_price=row.entry_price,
        entered_at=row.entered_at,
        closed_qty=row.closed_qty,
        exit_reason=row.exit_reason,
        exit_at=row.exit_at,
        realized_pnl_usdt=row.realized_pnl_usdt,
        fees_usdt=row.fees_usdt,
    )
    intent_rows = (
        await session.execute(
            select(BinanceTrendIntent)
            .where(BinanceTrendIntent.signal_key == signal_key)
            .order_by(BinanceTrendIntent.created_at, BinanceTrendIntent.client_order_id)
        )
    ).scalars()
    intents = [
        IntentRow(
            client_order_id=i.client_order_id,
            leg_key=i.leg_key,
            side=i.side,
            qty=i.qty,
            reduce_only=i.reduce_only,
            state=i.state,
            broker_status=i.broker_status,
            executed_qty=i.executed_qty,
            avg_price=i.avg_price,
        )
        for i in intent_rows
    ]
    return signal, intents


async def fetch_income(session: Any, signal: SignalRow) -> list[IncomeRow]:
    """Income rows attributed to ``signal`` by the windows proven now (SELECT only)."""
    if signal.entered_at is None:
        return []
    window_rows = (
        await session.execute(
            select(BinanceTrendSignal).where(
                BinanceTrendSignal.symbol == signal.symbol,
                BinanceTrendSignal.entered_at.is_not(None),
            )
        )
    ).scalars()
    windows = [
        HoldingWindow(
            signal_key=w.signal_key,
            symbol=w.symbol,
            side=w.side,
            entered_at=w.entered_at,
            exit_at=w.exit_at,
        )
        for w in window_rows
        if w.entered_at is not None
    ]
    income_rows = (
        await session.execute(
            select(BinanceUsdmIncome)
            .where(
                BinanceUsdmIncome.symbol == signal.symbol,
                BinanceUsdmIncome.income_type.in_(
                    (FUNDING_TYPE, COMMISSION_TYPE, REALIZED_TYPE)
                ),
                BinanceUsdmIncome.income_time >= signal.entered_at,
            )
            .order_by(BinanceUsdmIncome.income_time, BinanceUsdmIncome.id)
        )
    ).scalars()
    rows = [
        (r.income_type, r.symbol, r.income, r.asset, r.income_time, r.tran_id)
        for r in income_rows
    ]
    return _claims_for_round(signal, windows, rows)


def load_archive_evidence(
    root: Path, symbol: str, start: dt.datetime, end: dt.datetime
) -> ArchiveEvidence:
    """File-only read of the hk 7259 archive (pandas loaded lazily)."""
    from research.binance_archive.reader import read_um_funding, read_um_mark_klines_1h

    marks_frame = read_um_mark_klines_1h(root, symbol, start - MARK_BAR, end + MARK_BAR)
    funding_frame = read_um_funding(root, symbol, start, end)
    marks = tuple(
        MarkBar(
            open_time=row.open_time.to_pydatetime(),
            open_price=Decimal(str(row.open)),
        )
        for row in marks_frame.itertuples()
    )
    funding = tuple(
        FundingSettlement(
            calc_time=row.calc_time.to_pydatetime(),
            rate=Decimal(str(row.last_funding_rate)),
        )
        for row in funding_frame.itertuples()
    )
    return ArchiveEvidence(funding=funding, marks=marks, requested_end=end)


async def _collect(args: argparse.Namespace, url: Any) -> dict[str, Any]:
    engine = create_async_engine(url)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await begin_read_only(session)
            key = args.signal_key or await latest_signal_key(session)
            if key is None:
                raise RoundNotFound("no signal with entered_at")
            signal, intents = await fetch_round(session, key)
            income = await fetch_income(session, signal)
            await session.rollback()
    finally:
        await engine.dispose()
    archive: ArchiveEvidence | None = None
    if args.archive_root is not None and signal.entered_at is not None:
        end = signal.exit_at or dt.datetime.now(UTC)
        archive = load_archive_evidence(
            Path(args.archive_root), signal.symbol, signal.entered_at, end
        )
    return build_report(signal, intents, income, archive)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only TREND-TSMOM-v1 round report (no writes)."
    )
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--signal-key", help="signal_key of the round to trace.")
    which.add_argument(
        "--latest",
        action="store_true",
        help="Latest signal by entered_at (closed or still open).",
    )
    parser.add_argument("--database-url-env", default="DATABASE_URL")
    parser.add_argument(
        "--archive-root",
        default=None,
        help="Local Binance archive root (research.binance_archive). Enables mark and funding check.",
    )
    parser.add_argument("--format", choices=("md", "json"), default="md")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        url = database_url(args.database_url_env)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return EXIT_USAGE
    try:
        report = asyncio.run(_collect(args, url))
    except RoundNotFound as exc:
        print(
            json.dumps(
                {"error": "round_not_found", "key": str(exc)}, ensure_ascii=False
            ),
            file=sys.stderr,
        )
        return EXIT_NOT_FOUND
    except (SQLAlchemyError, OSError, ValueError) as exc:
        print(
            json.dumps(
                {"error": "read_failed", "class": type(exc).__name__},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return EXIT_NOT_FOUND
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report), end="")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
