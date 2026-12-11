"""Financial metrics from PIT-filtered OpenDART finstate_all snapshots."""

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from .catalog import Value

_HUNDRED_MILLION = Decimal(100_000_000)
_ACCOUNTS = {
    "eps": ("IS", "CIS", "ifrs-full_BasicEarningsLossPerShare"),
    "op_income": (
        "IS",
        "CIS",
        "dart_OperatingIncomeLoss",
        "ifrs-full_ProfitLossFromOperatingActivities",
    ),
    "total_asset": ("BS", "ifrs-full_Assets"),
    "total_equity_abs": ("BS", "ifrs-full_Equity"),
    "total_liab": ("BS", "ifrs-full_Liabilities"),
    "current_assets": ("BS", "ifrs-full_CurrentAssets"),
    "current_liab": ("BS", "ifrs-full_CurrentLiabilities"),
    "cash": ("BS", "ifrs-full_CashAndCashEquivalents"),
    "op_cashflow": ("CF", "ifrs-full_CashFlowsFromUsedInOperatingActivities"),
}


def _decimal(value: object) -> Decimal | None:
    try:
        parsed = Decimal(str(value).strip().replace(",", ""))
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _facts(row: Mapping[str, Any]) -> dict[str, Decimal]:
    facts = {
        key: value
        for key, column in (
            ("revenue", "revenue"),
            ("gross_profit_abs", "gross_profit"),
            ("net_income_abs", "net_income"),
            ("dps", "dividend_per_share"),
        )
        if (value := row.get(column)) is not None
    }
    payload = row.get("raw_payload") or {}
    entries = payload.get("income_statement") or []
    for key, match in _ACCOUNTS.items():
        amounts = {
            amount
            for entry in entries
            if entry.get("sj_div") in match and entry.get("account_id") in match
            if (amount := _decimal(entry.get("thstrm_amount"))) is not None
        }
        if len(amounts) == 1:
            facts[key] = amounts.pop()
    return facts


def ratio(numerator: Decimal | None, denominator: Decimal | None) -> Decimal | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return numerator / denominator


def _change(curr: Decimal | None, prev: Decimal | None) -> Decimal | None:
    divided = ratio(curr, prev)
    return (divided - 1) * 100 if divided is not None else None


def financial_metrics(
    rows: Sequence[Mapping[str, Any]],
    market_cap: Decimal | None,
) -> dict[str, Value]:
    annual = {
        r["period_end_date"].year: _facts(r)
        for r in rows
        if r["period_type"] == "annual"
    }
    quarterly = {
        4 * r["period_end_date"].year + (r["period_end_date"].month - 1) // 3: _facts(r)
        for r in rows
        if r["period_type"] == "quarterly"
    }
    output: dict[str, Decimal | None] = {}
    if quarterly:
        current = max(quarterly)
        # DART's Q4 row repeats the annual filing and is not a standalone EPS
        # quarter. Keep Q4 for period-end balance sheet comparisons.
        eps_quarters = {q: values for q, values in quarterly.items() if q % 4 != 3}
        if eps_quarters:
            latest_eps = max(eps_quarters)
            for name, lag in (("eps_growth_qoq", 1), ("eps_growth_4q", 4)):
                output[name] = _change(
                    eps_quarters[latest_eps].get("eps"),
                    eps_quarters.get(latest_eps - lag, {}).get("eps"),
                )
        for name, column in (
            ("equity_growth_qoq", "total_equity_abs"),
            ("asset_growth_qoq", "total_asset"),
            ("cash_growth_qoq", "cash"),
        ):
            output[name] = _change(
                quarterly[current].get(column),
                quarterly.get(current - 1, {}).get(column),
            )

    if not annual:
        return {key: value for key, value in output.items() if value is not None}

    year = max(annual)
    facts = annual[year]
    prev = annual.get(year - 1, {})
    for name, column in (
        ("eps_growth", "eps"),
        ("revenue_growth", "revenue"),
        ("operating_income_growth", "op_income"),
        ("net_income_growth", "net_income_abs"),
        ("gp_growth", "gross_profit_abs"),
        ("cash_growth_yoy", "cash"),
        ("equity_growth", "total_equity_abs"),
        ("asset_growth", "total_asset"),
        ("div_growth_yoy", "dps"),
    ):
        output[name] = _change(facts.get(column), prev.get(column))

    for name, numerator, denominator, factor in (
        ("gross_margin", "gross_profit_abs", "revenue", 100),
        ("operating_margin", "op_income", "revenue", 100),
        ("net_margin", "net_income_abs", "revenue", 100),
        ("debt_ratio", "total_liab", "total_equity_abs", 100),
        ("current_ratio", "current_assets", "current_liab", 100),
        ("roa", "net_income_abs", "total_asset", 100),
        ("gpa", "gross_profit_abs", "total_asset", 100),
        ("asset_turnover", "revenue", "total_asset", 100),
    ):
        value = ratio(facts.get(numerator), facts.get(denominator))
        if value is not None:
            output[name] = value * factor

    income, cashflow = facts.get("net_income_abs"), facts.get("op_cashflow")
    if income is not None and cashflow is not None:
        output["accruals"] = ratio(income - cashflow, facts.get("total_asset"))

    for name in (
        "revenue",
        "op_income",
        "net_income_abs",
        "gross_profit_abs",
        "op_cashflow",
        "total_asset",
        "total_equity_abs",
        "total_liab",
    ):
        if name in facts:
            output[name] = facts[name] / _HUNDRED_MILLION

    for name, base in (
        ("psr", "revenue"),
        ("pcr", "op_cashflow"),
        ("pgpr", "gross_profit_abs"),
        ("por", "op_income"),
    ):
        output[name] = ratio(market_cap, facts.get(base))

    output["dps"] = facts.get("dps")
    for streak in range(len(annual)):
        dps = annual.get(year - streak, {}).get("dps")
        if dps is None:
            break
        if dps == 0:
            output["div_streak_years"] = Decimal(streak)
            break
        if dps < 0:
            break
        if streak + 1 >= 10:
            # A proven lower bound is enough for the v1 >= 10 predicate.
            output["div_streak_years"] = Decimal(streak + 1)
    return {key: value for key, value in output.items() if value is not None}


def fnguide_annual_roe(rows: Sequence[Mapping[str, Any]]) -> Decimal | None:
    """Use the two latest contiguous annual points from one visible fact set."""
    facts: dict[tuple[date, str], set[Decimal]] = {}
    for row in rows:
        key = row["period_end"].replace(day=1), row["account_name"]
        values = facts.setdefault(key, set())
        if (value := _decimal(row["value"])) is not None:
            values.add(value)

    periods = sorted({period for period, _ in facts})
    if len(periods) < 2:
        return None
    prior, current = periods[-2:]
    if current.month != prior.month or current.year != prior.year + 1:
        return None

    current_income = facts.get((current, "당기순이익(지배)"), set())
    closing_equity = facts.get((current, "자본총계(지배)"), set())
    opening_equity = facts.get((prior, "자본총계(지배)"), set())
    if not len(current_income) == len(closing_equity) == len(opening_equity) == 1:
        return None
    returns = ratio(
        next(iter(current_income)), (sum(opening_equity) + sum(closing_equity)) / 2
    )
    return returns * 100 if returns is not None else None


_FNGUIDE_GRADE_ACCOUNTS = {
    ("income", "매출액(수익)"): "revenue",
    ("income", "매출액"): "revenue",
    ("income", "매출총이익"): "gross_profit_abs",
    ("income", "영업이익"): "op_income",
    ("income", "당기순이익"): "net_income_abs",
    ("balance", "부채총계"): "total_liab",
    ("balance", "자본총계"): "total_equity_abs",
    ("balance", "유동자산"): "current_assets",
    ("balance", "유동부채"): "current_liab",
}


def fnguide_grade_metrics(
    rows: Sequence[Mapping[str, Any]], market_cap: Decimal | None
) -> dict[str, Decimal]:
    """Annual actuals from the visible fact set (amounts in KRW 100m)."""
    periods: dict[date, dict[str, set[Decimal]]] = {}
    for row in rows:
        facts = periods.setdefault(row["period_end"].replace(day=1), {})
        key = _FNGUIDE_GRADE_ACCOUNTS[row["category"], row["account_name"]]
        if (value := _decimal(row["value"])) is not None:
            facts.setdefault(key, set()).add(value)
    if not periods:
        return {}
    current = max(periods)
    prior = current.replace(year=current.year - 1)

    def resolved(period: date) -> dict[str, Decimal]:
        return {
            key: next(iter(values))
            for key, values in periods.get(period, {}).items()
            if len(values) == 1
        }

    facts = resolved(current)
    before = resolved(prior)
    output = {
        key: _change(facts.get(account), before.get(account))
        for key, account in (
            ("revenue_growth", "revenue"),
            ("operating_income_growth", "op_income"),
            ("net_income_growth", "net_income_abs"),
        )
    }
    for key, numerator, denominator in (
        ("gross_margin", "gross_profit_abs", "revenue"),
        ("operating_margin", "op_income", "revenue"),
        ("debt_ratio", "total_liab", "total_equity_abs"),
        ("current_ratio", "current_assets", "current_liab"),
    ):
        value = ratio(facts.get(numerator), facts.get(denominator))
        if value is not None:
            output[key] = value * 100
    revenue = facts.get("revenue")
    if market_cap is not None and revenue is not None:
        output["psr"] = ratio(market_cap, revenue * _HUNDRED_MILLION)
    return {key: value for key, value in output.items() if value is not None}
