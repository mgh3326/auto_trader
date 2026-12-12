"""Derive KR screener metrics from PIT-selected company financial facts (KRW 100m).

Rows are natural-grain facts of ``financial_statement_values`` (hk 8730): ``category``,
``account_name``, ``account_group``, ``period_end`` (the period's last day),
``period_scope`` (``annual`` / ``interim``) and ``value``. Within one statement item
the periods are ranked, newest first: ``A0`` / ``A1`` are the latest and the previous
fiscal year, ``I0`` the latest interim period (cumulative to its quarter end) and
``I1`` the same quarter one year earlier. These are the same figures the provider
placed in its third/second annual column and its fourth/fifth period column.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from .financials import _change, _decimal, ratio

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


_STATEMENTS = frozenset({"income", "balance", "cashflow"})


def _month(period_end: date) -> date:
    return period_end.replace(day=1)


def _slots(
    rows: Sequence[Mapping[str, Any]],
) -> Mapping[tuple[str, str, str, date], str]:
    """Rank each statement item's annual and interim periods (newest first)."""
    periods: dict[tuple[str, str, str], set[date]] = defaultdict(set)
    for row in rows:
        if row["category"] in _STATEMENTS:
            periods[row["category"], row["account_name"], row["period_scope"]].add(
                _month(row["period_end"])
            )
    slots: dict[tuple[str, str, str, date], str] = {}
    for (category, item, scope), months in periods.items():
        newest = sorted(months, reverse=True)
        if scope == "annual":
            for name, month in zip(("A0", "A1"), newest, strict=False):
                slots[category, item, scope, month] = name
            continue
        # The year-ago comparative is the same quarter one year earlier, not merely
        # the second-newest period: after a quarter rollover the append-only table
        # still holds the previous quarter (hk 8730 review).
        slots[category, item, scope, newest[0]] = "I0"
        year_ago = newest[0].replace(year=newest[0].year - 1)
        if year_ago in months:
            slots[category, item, scope, year_ago] = "I1"
    return slots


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


def reporting_series(
    rows: Sequence[Mapping[str, Any]],
) -> list[list[Mapping[str, Any]]]:
    by_basis: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        by_basis[row.get("basis", "fnguide")].append(row)
    return [by_basis[basis] for basis in ("CFS", "OFS", "fnguide") if basis in by_basis]


def fnguide_metrics(
    rows: Sequence[Mapping[str, Any]], day: date, cap: Decimal | None
) -> dict[str, Decimal]:
    result: dict[str, Decimal] = {}
    for series in reporting_series(rows):
        for metric, value in _series_metrics(series, day, cap).items():
            result.setdefault(metric, value)
    return result


def _series_metrics(
    rows: Sequence[Mapping[str, Any]], day: date, cap: Decimal | None
) -> dict[str, Decimal]:
    """Use the latest visible revision of each fact. Reject ambiguous facts and forecasts."""
    facts: dict[tuple[str, str, str], dict[date, set[Decimal]]] = defaultdict(
        lambda: defaultdict(set)
    )
    slots = _slots(rows)
    for row in rows:
        section, item, scope = row["category"], row["account_name"], row["period_scope"]
        period = _month(row["period_end"])
        if period >= day.replace(day=1):
            continue
        group = row["account_group"]
        if section == "valuation_index":
            if item == "EPS" and (group != "3" or scope == "interim"):
                continue
            if item == "EBITDA" and group != "3":
                continue
            if item in {"FCF", "CAPEX"} and group != "4":
                continue
            if item == "매출액" and (group != "1" or scope != "interim"):
                continue
        slot = ""
        if section in _STATEMENTS:
            slot = slots.get((section, item, scope, period), "")
            if not slot:
                continue
        values = facts[section, item, slot][period]
        if (value := _decimal(row["value"])) is not None:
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
        annual = latest(section, item, "A0")
        current = latest(section, item, "I0")
        if current[0] == date.min:
            return annual
        return current[0], _trailing(annual, current, latest(section, item, "I1"))

    ttm = {key: trailing("income", item) for key, item in _INCOME.items()}
    ttm["op_cashflow"] = trailing("cashflow", _CASHFLOW)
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
        latest("balance", item, slot)[0]
        for item in _BALANCE.values()
        for slot in ("A0", "I0")
    )
    for key, item in _BALANCE.items():
        annual_date, annual = latest("balance", item, "A0")
        period, value = latest("balance", item, "I0")
        balance[key] = (
            value
            if period == balance_date
            else annual
            if annual_date == balance_date
            else None
        )
        prior = latest("balance", item, "A1")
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
    quarter_date, quarter_revenue = latest("valuation_index", "매출액")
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
        income_date, income = latest("income", _INCOME["net_income_abs"], "I0")
        cashflow_date, op_cashflow = latest("cashflow", _CASHFLOW, "I0")
        if income_date != cashflow_date:
            op_cashflow = None
    if income_date == balance_date and income is not None and op_cashflow is not None:
        out["accruals"] = ratio(income - op_cashflow, balance["total_asset"])

    for name, item in (("ebitda_abs", "EBITDA"), ("ev_ebitda", "EV/EBITDA")):
        out[name] = latest("valuation_index", item)[1]
    if (multiple := out["ev_ebitda"]) is not None and multiple > 0:
        out["evebitda_rev"] = 1 / multiple

    # Invest group 4 publishes a section-consistent FCF/CAPEX pair.
    fcf_date, fcf = latest("valuation_index", "FCF")
    capex_date, capex = latest("valuation_index", "CAPEX")
    if fcf_date == capex_date and fcf is not None and capex is not None:
        out["fcf_abs"] = fcf
        out["capex"] = capex
        if cap is not None and cap > 0:
            out["fcf_yield"] = fcf * _EOK / cap * 100

    dps = series("dividend", "DPS")
    paid_period = max(dps, default=date.min)
    out["dps"] = dps.get(paid_period)
    if paid_period.year > 1:
        out["div_growth_yoy"] = _change(
            dps[paid_period], dps.get(paid_period.replace(year=paid_period.year - 1))
        )

    for key, section, item in (
        ("eps_growth", "valuation_index", "EPS"),
        ("gp_growth", "income", "매출총이익"),
    ):
        if section == "valuation_index":
            points = series(section, item)
            periods = sorted(points)
            if (
                len(periods) >= 2
                and periods[-1].month == periods[-2].month
                and periods[-1].year == periods[-2].year + 1
            ):
                out[key] = _change(points[periods[-1]], points[periods[-2]])
        else:
            current_date, current = latest(section, item, "A0")
            prior_date, prior = latest(section, item, "A1")
            if (
                current_date.year == prior_date.year + 1
                and current_date.month == prior_date.month
            ):
                out[key] = _change(current, prior)
    return {key: value for key, value in out.items() if value is not None}
