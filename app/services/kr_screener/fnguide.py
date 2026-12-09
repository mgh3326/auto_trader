"""Derive KR screener metrics from PIT-selected FnGuide actuals (KRW 100m)."""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from .financials import _change, _decimal, ratio

_PERIOD = re.compile(r"([0-9]{4})/(0[1-9]|1[0-2])(?: \((최근분기|전년동기)\))?")
_EOK = Decimal(100_000_000)
_INCOME = {
    "revenue": "매출액(수익)",
    "gross_profit_abs": "매출총이익",
    "op_income": "영업이익",
    "net_income_abs": "(지배주주지분)당기순이익",
    "pretax": "법인세비용차감전계속사업이익",
    "tax": "법인세비용",
}
_BALANCE = {
    "total_asset": "자산총계",
    "total_equity_abs": "지배주주지분",
    "total_liab": "부채총계",
    "current_assets": "유동자산",
    "current_liab": "유동부채",
    "cash": "현금및현금성자산",
    "short_debt": "단기차입금",
    "long_debt": "장기차입금",
    "bonds": "사채",
    "debt_due": "유동성장기부채",
}
_CASHFLOW = "영업활동으로인한현금흐름"


def _period(label: str | None) -> date | None:
    match = _PERIOD.fullmatch(label or "")
    return date(int(match[1]), int(match[2]), 1) if match and int(match[1]) else None


def _trailing(
    annual: tuple[date, Decimal | None],
    latest: tuple[date, Decimal | None],
    year_ago: tuple[date, Decimal | None],
) -> Decimal | None:
    annual_date, base = annual
    latest_date, current = latest
    prior_date, previous = year_ago
    if latest_date == annual_date:
        return base
    months = (
        (latest_date.year - annual_date.year) * 12
        + latest_date.month
        - annual_date.month
    )
    if (
        base is None
        or current is None
        or previous is None
        or latest_date.year != prior_date.year + 1
        or latest_date.month != prior_date.month
        or not prior_date < annual_date < latest_date
        or months not in (3, 6, 9)
    ):
        return None
    return base + current - previous


def fnguide_metrics(
    rows: Sequence[Mapping[str, Any]], day: date, cap: Decimal | None
) -> dict[str, Decimal]:
    """Use a single visible version per page. Reject ambiguous facts and forecasts."""
    facts: dict[tuple[str, str, str], dict[date, set[Decimal]]] = defaultdict(
        lambda: defaultdict(set)
    )
    for row in rows:
        section, item, column = row["section"], row["item_name"], row["column_key"]
        period = _period(row["column_label"])
        if period is None or period >= day.replace(day=1):
            continue
        if section == "invValueIndex":
            group = (row["item_qualifier"] or "").split("|")[0]
            if item == "EPS" and (group != "GRP_CD=3" or column == "VAL5"):
                continue
            if item == "EBITDA" and group != "GRP_CD=3":
                continue
            if item in {"FCF", "CAPEX"} and group != "GRP_CD=4":
                continue
            if item == "매출액" and (group != "GRP_CD=1" or column != "VAL5"):
                continue
        slot = column if section.startswith("fin") else ""
        values = facts[section, item, slot][period]
        if (value := _decimal(row["value_text"])) is not None:
            values.add(value)

    def series(section: str, item: str, slot: str = "") -> dict[date, Decimal | None]:
        return {
            period: next(iter(values)) if len(values) == 1 else None
            for period, values in facts.get((section, item, slot), {}).items()
        }

    def latest(section: str, item: str, slot: str = "") -> tuple[date, Decimal | None]:
        points = series(section, item, slot)
        period = max(points, default=date.min)
        return period, points.get(period)

    def trailing(section: str, item: str) -> tuple[date, Decimal | None]:
        annual = latest(section, item, "VAL3")
        current = latest(section, item, "VAL4")
        if current[0] == date.min:
            return annual
        return current[0], _trailing(annual, current, latest(section, item, "VAL5"))

    ttm = {key: trailing("finIncome", item) for key, item in _INCOME.items()}
    ttm["op_cashflow"] = trailing("finCashFlow", _CASHFLOW)
    facts_ttm = {key: value for key, (_, value) in ttm.items()}
    income_date = max(
        period for key, (period, _) in ttm.items() if key != "op_cashflow"
    )
    for key in _INCOME:
        if ttm[key][0] != income_date:
            facts_ttm[key] = None
    # Cashflow pages can omit the comparable YTD column. Preserve a missing TTM
    # unless the page exposes that specific field with matching periods.
    balance = {}
    out: dict[str, Decimal | None] = {}
    balance_date = max(
        latest("finBalance", item, slot)[0]
        for item in _BALANCE.values()
        for slot in ("VAL3", "VAL4")
    )
    for key, item in _BALANCE.items():
        annual_date, annual = latest("finBalance", item, "VAL3")
        period, value = latest("finBalance", item, "VAL4")
        balance[key] = (
            value
            if period == balance_date
            else annual
            if annual_date == balance_date
            else None
        )
        prior = latest("finBalance", item, "VAL2")
        if (
            key in {"cash", "total_asset", "total_equity_abs"}
            and prior[0].year + 1 == annual_date.year
            and prior[0].month == annual_date.month
        ):
            metric = {
                "cash": "cash_growth_yoy",
                "total_asset": "asset_growth",
                "total_equity_abs": "equity_growth",
            }[key]
            out[metric] = _change(annual, prior[1])

    for key in (
        "revenue",
        "gross_profit_abs",
        "op_income",
        "net_income_abs",
        "op_cashflow",
    ):
        out[key] = facts_ttm[key]
    for key in ("total_asset", "total_equity_abs", "total_liab"):
        out[key] = balance[key]

    same_end = balance_date == income_date
    return_assets = balance["total_asset"] if same_end else None
    return_equity = balance["total_equity_abs"] if same_end else None
    for key, numerator, denominator in (
        ("roe", facts_ttm["net_income_abs"], return_equity),
        ("roa", facts_ttm["net_income_abs"], return_assets),
        ("gross_margin", facts_ttm["gross_profit_abs"], facts_ttm["revenue"]),
        ("operating_margin", facts_ttm["op_income"], facts_ttm["revenue"]),
        ("net_margin", facts_ttm["net_income_abs"], facts_ttm["revenue"]),
        ("gpa", facts_ttm["gross_profit_abs"], return_assets),
        ("debt_ratio", balance["total_liab"], balance["total_equity_abs"]),
        ("current_ratio", balance["current_assets"], balance["current_liab"]),
        ("asset_turnover_ttm", facts_ttm["revenue"], return_assets),
    ):
        if (value := ratio(numerator, denominator)) is not None:
            out[key] = value * 100
    for key, amount in (
        ("per", facts_ttm["net_income_abs"]),
        ("pbr", balance["total_equity_abs"]),
        ("psr", facts_ttm["revenue"]),
        ("pgpr", facts_ttm["gross_profit_abs"]),
        ("por", facts_ttm["op_income"]),
        ("pcr", facts_ttm["op_cashflow"]),
    ):
        if cap is None:
            continue
        if key == "per" and amount:
            out[key] = cap / _EOK / amount
        else:
            out[key] = ratio(cap / _EOK, amount)
    out["gross_margin_ttm"] = out.get("gross_margin")
    quarter_date, quarter_revenue = latest("invValueIndex", "매출액")
    if quarter_date == balance_date:
        turnover = ratio(quarter_revenue, balance["total_asset"])
        if turnover is not None:
            out["asset_turnover"] = turnover * 400
    equity, cash = balance["total_equity_abs"], balance["cash"]
    borrowings = [
        balance[key] for key in ("short_debt", "long_debt", "bonds", "debt_due")
    ]
    tax_rate = ratio(facts_ttm["tax"], facts_ttm["pretax"])
    operating = facts_ttm["op_income"]
    if (
        equity is not None
        and cash is not None
        and all(debt is not None for debt in borrowings)
    ):
        capital = equity + sum(debt for debt in borrowings if debt is not None) - cash
        if capital > 0:
            out["ic"] = capital
            if (
                same_end
                and operating is not None
                and tax_rate is not None
                and 0 <= tax_rate <= 1
            ):
                roic = operating * (1 - tax_rate) / capital * 100
                out["roic"] = roic
                if roic > 0:
                    out["roic_rev"] = 1 / roic

    income, op_cashflow = facts_ttm["net_income_abs"], facts_ttm["op_cashflow"]
    if (
        income is None
        or op_cashflow is None
        or ttm["net_income_abs"][0] != ttm["op_cashflow"][0]
    ):
        income_date, income = latest("finIncome", _INCOME["net_income_abs"], "VAL4")
        cashflow_date, op_cashflow = latest("finCashFlow", _CASHFLOW, "VAL4")
        if income_date != cashflow_date:
            op_cashflow = None
    if income is not None and op_cashflow is not None:
        out["accruals"] = ratio(income - op_cashflow, balance["total_asset"])

    for name, item in (("ebitda_abs", "EBITDA"), ("ev_ebitda", "EV/EBITDA")):
        out[name] = latest("invValueIndex", item)[1]
    if (multiple := out["ev_ebitda"]) is not None and multiple > 0:
        out["evebitda_rev"] = 1 / multiple

    # Invest group 4 publishes a section-consistent FCF/CAPEX pair.
    fcf_date, fcf = latest("invValueIndex", "FCF")
    capex_date, capex = latest("invValueIndex", "CAPEX")
    if fcf_date == capex_date and fcf is not None and capex is not None:
        out["fcf_abs"] = fcf
        out["capex"] = capex
        if cap is not None and cap > 0:
            out["fcf_yield"] = fcf * _EOK / cap * 100

    dps = series("invDividend", "DPS")
    paid_period = max(dps, default=date.min)
    out["dps"] = dps.get(paid_period)
    out["payout_ratio"] = latest("invDividend", "배당성향")[1]
    if paid_period.year > 1:
        out["div_growth_yoy"] = _change(
            dps[paid_period], dps.get(paid_period.replace(year=paid_period.year - 1))
        )

    for key, section, item in (
        ("eps_growth", "invValueIndex", "EPS"),
        ("gp_growth", "finIncome", "매출총이익"),
    ):
        if section == "invValueIndex":
            points = series(section, item)
            periods = sorted(points)
            if (
                len(periods) >= 2
                and periods[-1].month == periods[-2].month
                and periods[-1].year == periods[-2].year + 1
            ):
                out[key] = _change(points[periods[-1]], points[periods[-2]])
        else:
            current_date, current = latest(section, item, "VAL3")
            prior_date, prior = latest(section, item, "VAL2")
            if (
                current_date.year == prior_date.year + 1
                and current_date.month == prior_date.month
            ):
                out[key] = _change(current, prior)
    return {key: value for key, value in out.items() if value is not None}
