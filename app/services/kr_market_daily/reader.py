"""Read-only facts projection for summaries and alerts."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.kr_market_daily import (
    KRMarketBreadth,
    KRMarketDepositCredit,
    KRMarketInvestorIntraday,
    KRMarketInvestorNet,
    KRMarketInvestorNetRevision,
)
from app.services.kr_market_daily.revisions import CONFIRMED, TENTATIVE

PROVISIONAL = "provisional"


def _decimal(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _investor_payload(row: Any) -> dict[str, Any]:
    return {
        "investor_code": row.investor_code,
        "investor_name": row.investor_name,
        "net_amount": _decimal(row.net_amount),
        "buy_amount": _decimal(row.buy_amount),
        "sell_amount": _decimal(row.sell_amount),
        "buy_quantity": _decimal(row.buy_quantity),
        "sell_quantity": _decimal(row.sell_quantity),
        "amount_unit": row.amount_unit,
        "quantity_unit": row.quantity_unit,
    }


def _effective_investor_rows(
    base_rows: list[Any], revision_rows: list[Any]
) -> dict[str, list[dict[str, Any]]]:
    """Per market and group: the latest confirmed value, else the latest value.

    The first observation is tentative (revision 0). Revisions carry their own basis.
    """
    candidates: dict[tuple[str, str], list[tuple[int, str, Any]]] = {}
    for row in base_rows:
        candidates.setdefault((row.market, row.investor_code), []).append(
            (0, TENTATIVE, row)
        )
    for row in revision_rows:
        candidates.setdefault((row.market, row.investor_code), []).append(
            (row.revision_seq, row.basis, row)
        )
    result: dict[str, list[dict[str, Any]]] = {}
    for (market, _code), options in sorted(candidates.items()):
        options.sort(key=lambda item: item[0])
        confirmed = [item for item in options if item[1] == CONFIRMED]
        seq, basis, row = (confirmed or options)[-1]
        result.setdefault(market, []).append(
            {
                **_investor_payload(row),
                "basis": basis,
                "revision_seq": seq,
                "first_received_at": row.first_received_at.isoformat(),
            }
        )
    return result


async def _read_intraday(session: AsyncSession, today: date) -> dict[str, Any]:
    latest = (
        select(
            KRMarketInvestorIntraday.venue,
            KRMarketInvestorIntraday.market,
            func.max(KRMarketInvestorIntraday.provider_at).label("provider_at"),
        )
        .where(KRMarketInvestorIntraday.trade_date == today)
        .group_by(KRMarketInvestorIntraday.venue, KRMarketInvestorIntraday.market)
        .subquery()
    )
    rows = (
        (
            await session.execute(
                select(KRMarketInvestorIntraday)
                .join(
                    latest,
                    and_(
                        KRMarketInvestorIntraday.venue == latest.c.venue,
                        KRMarketInvestorIntraday.market == latest.c.market,
                        KRMarketInvestorIntraday.provider_at == latest.c.provider_at,
                    ),
                )
                .where(KRMarketInvestorIntraday.trade_date == today)
                .order_by(
                    KRMarketInvestorIntraday.venue,
                    KRMarketInvestorIntraday.market,
                    KRMarketInvestorIntraday.investor_code,
                )
            )
        )
        .scalars()
        .all()
    )
    series: dict[str, dict[str, Any] | None] = {
        f"{venue}_{market}": None
        for venue in ("KRX", "NXT")
        for market in ("KOSPI", "KOSDAQ")
    }
    for row in rows:
        key = f"{row.venue}_{row.market}"
        if key not in series:
            continue
        if series[key] is None:
            series[key] = {
                "basis": PROVISIONAL,
                "provider_at": row.provider_at.isoformat(),
                "first_received_at": row.first_received_at.isoformat(),
                "groups": [],
            }
        series[key]["groups"].append(_investor_payload(row))
    missing = all(value is None for value in series.values())
    partial = any(value is None for value in series.values())
    return {
        "value": series,
        "reason": "intraday_missing"
        if missing
        else "intraday_series_missing"
        if partial
        else None,
    }


async def read_market_daily_context(
    session: AsyncSession, today: date
) -> dict[str, Any]:
    """Return current breadth, investor groups, provisional intraday and deposit/credit.

    ``investor_groups`` prefers the confirmed daily value of each group over the
    tentative first observation and states the ``basis`` per row and per market
    (``confirmed`` only when every group of the market is confirmed). The separate
    ``investor_intraday`` block is the latest provisional cumulative snapshot and is
    never mixed into ``investor_groups``.
    """
    breadth_rows = (
        (
            await session.execute(
                select(KRMarketBreadth).order_by(KRMarketBreadth.observed_at.desc())
            )
        )
        .scalars()
        .all()
    )
    latest_breadth: dict[str, dict[str, Any] | None] = {"KOSPI": None, "KOSDAQ": None}
    for row in breadth_rows:
        if row.market in latest_breadth and latest_breadth[row.market] is None:
            latest_breadth[row.market] = {
                "trade_date": row.trade_date.isoformat(),
                "observed_at": row.observed_at.isoformat(),
                "session_label": row.session_label,
                "up": row.up_count,
                "down": row.down_count,
                "flat": row.flat_count,
                "total": row.total_count,
                "fetched": row.fetched_count,
                "complete": row.complete,
            }

    base_rows = list(
        (
            await session.execute(
                select(KRMarketInvestorNet)
                .where(KRMarketInvestorNet.trade_date == today)
                .order_by(KRMarketInvestorNet.market, KRMarketInvestorNet.investor_code)
            )
        )
        .scalars()
        .all()
    )
    revision_rows = list(
        (
            await session.execute(
                select(KRMarketInvestorNetRevision)
                .where(KRMarketInvestorNetRevision.trade_date == today)
                .order_by(
                    KRMarketInvestorNetRevision.market,
                    KRMarketInvestorNetRevision.investor_code,
                    KRMarketInvestorNetRevision.revision_seq,
                )
            )
        )
        .scalars()
        .all()
    )
    effective = _effective_investor_rows(base_rows, revision_rows)
    investor_groups: dict[str, list[dict[str, Any]] | None] = {
        "KOSPI": effective.get("KOSPI"),
        "KOSDAQ": effective.get("KOSDAQ"),
    }
    # Every group of a market must be confirmed for the market to count as confirmed.
    investor_basis: dict[str, str | None] = {
        market: None
        if rows is None
        else CONFIRMED
        if all(item["basis"] == CONFIRMED for item in rows)
        else TENTATIVE
        for market, rows in investor_groups.items()
    }
    intraday = await _read_intraday(session, today)

    deposit = (
        (
            await session.execute(
                select(KRMarketDepositCredit)
                .order_by(KRMarketDepositCredit.bizdate.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    deposit_value = (
        None
        if deposit is None
        else {
            "bizdate": deposit.bizdate.isoformat(),
            "customer_deposit": _decimal(deposit.customer_deposit),
            "credit_loan": _decimal(deposit.credit_loan),
            "credit_loan_diff": _decimal(deposit.credit_loan_diff),
            "beneficiary_certificate": _decimal(deposit.beneficiary_certificate),
            "amount_unit": deposit.amount_unit,
        }
    )
    breadth_missing = all(value is None for value in latest_breadth.values())
    breadth_partial = any(value is None for value in latest_breadth.values())
    investors_missing = all(value is None for value in investor_groups.values())
    investors_partial = any(value is None for value in investor_groups.values())
    return {
        "latest_breadth": {
            "value": latest_breadth,
            "reason": "breadth_missing"
            if breadth_missing
            else "breadth_market_missing"
            if breadth_partial
            else None,
        },
        "investor_groups": {
            "value": investor_groups,
            "basis": investor_basis,
            "reason": "investor_groups_missing"
            if investors_missing
            else "investor_market_missing"
            if investors_partial
            else None,
        },
        "investor_intraday": intraday,
        "deposit_credit": {
            "value": deposit_value,
            "reason": "deposit_credit_missing" if deposit_value is None else None,
        },
    }


async def read_latest_investor_context(
    session: AsyncSession, on_or_before: date
) -> dict[str, Any]:
    """Read the latest stored investor groups and intraday series up to a date.

    Confirmed daily values are selected independently per investor group, so a
    pre-confirmation read can still use an older confirmed row. Intraday series
    are selected by their provider timestamp across dates, keeping the last
    stored snapshot available on weekends and exchange holidays.
    """
    daily_rows = list(
        (
            await session.execute(
                select(KRMarketInvestorNet)
                .where(KRMarketInvestorNet.trade_date <= on_or_before)
                .order_by(KRMarketInvestorNet.trade_date)
            )
        )
        .scalars()
        .all()
    )
    revision_rows = list(
        (
            await session.execute(
                select(KRMarketInvestorNetRevision)
                .where(KRMarketInvestorNetRevision.trade_date <= on_or_before)
                .order_by(
                    KRMarketInvestorNetRevision.trade_date,
                    KRMarketInvestorNetRevision.revision_seq,
                )
            )
        )
        .scalars()
        .all()
    )
    candidates: dict[tuple[str, str], list[tuple[date, int, str, Any]]] = {}
    for row in daily_rows:
        candidates.setdefault((row.market, row.investor_code), []).append(
            (row.trade_date, 0, TENTATIVE, row)
        )
    for row in revision_rows:
        candidates.setdefault((row.market, row.investor_code), []).append(
            (row.trade_date, row.revision_seq, row.basis, row)
        )
    groups: dict[str, list[dict[str, Any]]] = {}
    for (market, _), options in sorted(candidates.items()):
        confirmed = [item for item in options if item[2] == CONFIRMED]
        trade_date, sequence, basis, row = max(
            confirmed or options, key=lambda x: (x[0], x[1])
        )
        groups.setdefault(market, []).append(
            {
                **_investor_payload(row),
                "basis": basis,
                "revision_seq": sequence,
                "trade_date": trade_date.isoformat(),
                "first_received_at": row.first_received_at.isoformat(),
            }
        )

    latest_intraday = (
        select(
            KRMarketInvestorIntraday.venue,
            KRMarketInvestorIntraday.market,
            func.max(KRMarketInvestorIntraday.provider_at).label("provider_at"),
        )
        .where(KRMarketInvestorIntraday.trade_date <= on_or_before)
        .group_by(KRMarketInvestorIntraday.venue, KRMarketInvestorIntraday.market)
        .subquery()
    )
    intraday_rows = list(
        (
            await session.execute(
                select(KRMarketInvestorIntraday)
                .join(
                    latest_intraday,
                    and_(
                        KRMarketInvestorIntraday.venue == latest_intraday.c.venue,
                        KRMarketInvestorIntraday.market == latest_intraday.c.market,
                        KRMarketInvestorIntraday.provider_at
                        == latest_intraday.c.provider_at,
                    ),
                )
                .order_by(
                    KRMarketInvestorIntraday.venue,
                    KRMarketInvestorIntraday.market,
                    KRMarketInvestorIntraday.investor_code,
                )
            )
        )
        .scalars()
        .all()
    )
    series: dict[str, dict[str, Any]] = {}
    for row in intraday_rows:
        key = f"{row.venue}_{row.market}"
        if key not in series:
            series[key] = {
                "basis": PROVISIONAL,
                "provider_at": row.provider_at.isoformat(),
                "first_received_at": row.first_received_at.isoformat(),
                "trade_date": row.trade_date.isoformat(),
                "groups": [],
            }
        series[key]["groups"].append(_investor_payload(row))
    keys = [
        f"{venue}_{market}"
        for venue in ("KRX", "NXT")
        for market in ("KOSPI", "KOSDAQ")
    ]
    return {
        "investor_groups": {
            "value": {key: groups.get(key) for key in ("KOSPI", "KOSDAQ")},
            "reason": "investor_groups_missing" if not groups else None,
        },
        "investor_intraday": {
            "value": {key: series.get(key) for key in keys},
            "reason": "intraday_missing" if not series else None,
        },
    }
