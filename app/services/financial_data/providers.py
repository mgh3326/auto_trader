"""OpenDART statements and Naver mobile consensus at collection time."""

import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx

from app.core.timezone import KST
from app.services.financial_data.facts import EstimateFact, StatementFact, period_end
from app.services.fnguide_consensus.parser import ParsedPage, to_exact_decimal

DART_URL = "https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json"
NAVER_INTEGRATION_URL = "https://m.stock.naver.com/api/stock/{code}/integration"
DART_PROFILE_URL = "https://opendart.fss.or.kr/api/company.json"
DART_SOURCE = "opendart"
NAVER_SOURCE = "naver"
#: OpenDART's placeholder for a line with no standard account code (hk 10448)
UNSTANDARDIZED_ACCOUNT = "-표준계정코드 미사용-"
REPORT_MONTH = {"11013": 3, "11012": 6, "11014": 9, "11011": 12}
CATEGORIES = {
    "BS": "balance",
    "IS": "income",
    "CIS": "income",
    "CF": "cashflow",
    "SCE": "balance",
}


class ProviderError(ValueError):
    """A closed error code safe to include in collection summaries."""


def _page(
    symbol: str, name: str, received: datetime, url: str, count: int
) -> ParsedPage:
    return ParsedPage(
        symbol,
        name,
        received.astimezone(KST).date(),
        received,
        url,
        None,
        None,
        "parsed" if count else "no_values",
        None if count else "no_values_present",
        [],
        [],
    )


def _amount(raw: Any) -> tuple[Decimal | None, str | None]:
    exact, why = to_exact_decimal(raw)
    return (Decimal(exact) if exact is not None else None), why


def dart_page(
    symbol: str,
    year: int,
    report: str,
    division: str,
    rows: list[dict[str, Any]],
    received: datetime,
) -> ParsedPage:
    month = REPORT_MONTH[report]
    annual = month == 12
    receipts = {str(row.get("rcept_no", "")) for row in rows}
    if len(receipts) != 1 or not re.fullmatch(r"[0-9]{14}", next(iter(receipts))):
        raise ProviderError("dart_filing_identity")
    receipt = receipts.pop()
    facts: dict[tuple, StatementFact] = {}
    missing_facts: dict[tuple, StatementFact] = {}
    # hk 10448: keys whose unstandardized account carries two differing amounts. Left out
    # whatever the row order; a later row cannot re-add them, whether populated or not.
    left_out: set[tuple] = set()
    for row in rows:
        sheet = row.get("sj_div")
        if sheet not in CATEGORIES or not isinstance(row.get("account_nm"), str):
            raise ProviderError("dart_account_shape")
        code = str(row.get("account_id") or "")
        detail = str(row.get("account_detail") or "").strip()
        if annual:
            columns = [
                (year - lag, 12, "annual", key)
                for lag, key in enumerate(
                    ("thstrm_amount", "frmtrm_amount", "bfefrmtrm_amount")
                )
            ]
        elif sheet in {"IS", "CIS"}:
            columns = [
                (year, month, "interim", "thstrm_add_amount"),
                (year - 1, month, "interim", "frmtrm_add_amount"),
            ]
            if month == 3:
                columns = [
                    (year, month, "interim", "thstrm_amount"),
                    (year - 1, month, "interim", "frmtrm_q_amount"),
                ]
        else:
            columns = [
                (year, month, "interim", "thstrm_amount"),
                (
                    year - 1,
                    12 if sheet in {"BS", "SCE"} else month,
                    "annual" if sheet in {"BS", "SCE"} else "interim",
                    "frmtrm_amount",
                ),
            ]
            if sheet == "SCE":
                # No cross-period inference for equity movements.
                columns = columns[:1]
        parsed = [(y, m, scope, *_amount(row.get(key))) for y, m, scope, key in columns]
        all_missing = all(value is None for _, _, _, value, _ in parsed)
        for y, m, scope, value, reason in parsed:
            label = f"{y}/{m:02d}"
            end = period_end(label)
            assert end is not None
            basis = "direct" if y == year else f"comparative/{year}/{report}"
            fact = StatementFact(
                CATEGORIES[sheet],
                code if len(code) <= 20 else "",
                row["account_nm"].strip(),
                "",
                f"{division}|{sheet}|{code}|{basis}|{detail}",
                end,
                scope,
                label,
                value,
                reason,
                row.get("currency"),
                None,
                None,
                None,
                None,
            )
            if fact.key in left_out:
                continue
            if all_missing:
                missing_facts.setdefault(fact.key, fact)
                continue
            prior = facts.get(fact.key)
            if prior is None:
                facts[fact.key] = fact
            elif prior.state == fact.state:
                continue
            elif code != UNSTANDARDIZED_ACCOUNT:
                # The fact key carries the account code, so the current row's code is the
                # key's code: a standard code keeps the rule it always had.
                raise ProviderError("dart_conflicting_account")
            elif prior.value is None and fact.value is not None:
                # Placeholder (hk 10448): a populated amount wins over an absent one.
                facts[fact.key] = fact
            elif prior.value is not None and fact.value is None:
                continue
            elif prior.value is not None and fact.value is not None:
                # Two different populated amounts: the key is left out, in any row order.
                facts.pop(fact.key, None)
                left_out.add(fact.key)
            # Both absent with different reasons: no amount on either side, so no conflict;
            # the first absent state stays until a populated amount replaces it.
    for key, fact in missing_facts.items():
        if key not in left_out:
            facts.setdefault(key, fact)
    url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={receipt}"
    page = _page(symbol, f"DART:{year}:{report}", received, url, len(facts))
    page.statements.extend(facts.values())
    page.conflicting_facts = len(left_out)
    return page


def naver_page(symbol: str, payload: Any, received: datetime) -> ParsedPage:
    if not isinstance(payload, dict) or payload.get("itemCode") != symbol:
        raise ProviderError("naver_symbol")
    consensus = payload.get("consensusInfo")
    if consensus is None:
        consensus = {}
    elif not isinstance(consensus, dict) or consensus.get("itemCode") != symbol:
        raise ProviderError("naver_consensus_symbol")
    infos = payload.get("totalInfos")
    if not isinstance(infos, list) or any(not isinstance(item, dict) for item in infos):
        raise ProviderError("naver_total_infos")
    eps = [item.get("value") for item in infos if item.get("code") == "cnsEps"]
    if len(eps) > 1:
        raise ProviderError("naver_duplicate_eps")
    eps_raw = eps[0] if eps else None
    if isinstance(eps_raw, str):
        eps_raw = eps_raw.removesuffix("원").strip()
    basis = consensus.get("createDate")
    if not isinstance(basis, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}", basis
    ):
        basis = None
    estimates = []
    for metric, raw, label, unit in (
        (
            "목표주가",
            consensus.get("priceTargetMean"),
            f"평균 목표주가 ({basis})" if basis else "평균 목표주가",
            "KRW",
        ),
        (
            "투자의견(점수)",
            consensus.get("recommMean"),
            f"평균 투자의견 ({basis})" if basis else "평균 투자의견",
            None,
        ),
        ("EPS", eps_raw, "추정EPS", "KRW"),
    ):
        value, reason = _amount(raw)
        estimates.append(
            EstimateFact(metric, "current", label, value, reason, unit, None)
        )
    populated = any(fact.value is not None for fact in estimates)
    page = _page(
        symbol,
        "Consensus",
        received,
        NAVER_INTEGRATION_URL.format(code=symbol),
        int(populated),
    )
    if populated:
        page.estimates.extend(estimates)
    return page


async def get_json(
    client: httpx.AsyncClient, url: str, **params: Any
) -> tuple[Any, datetime]:
    try:
        response = await client.get(url, params=params)
        received = datetime.now(KST)
        response.raise_for_status()
        return response.json(), received
    except httpx.HTTPStatusError as exc:
        raise ProviderError(f"http_{exc.response.status_code}") from None
    except (httpx.RequestError, ValueError):
        raise ProviderError("transport_or_json") from None


def _dart_status(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise ProviderError("dart_response_shape")
    status = payload.get("status")
    if status in ("010", "011", "012", "020", "800", "901"):
        raise ProviderError(f"dart_stop_{status}")
    if status not in ("000", "013"):
        raise ProviderError("dart_response_status")
    return status


async def dart_fiscal_month(
    client: httpx.AsyncClient,
    api_key: str,
    symbol: str,
    corp_code: str,
) -> str | None:
    payload, _ = await get_json(
        client, DART_PROFILE_URL, crtfc_key=api_key, corp_code=corp_code
    )
    if _dart_status(payload) == "013":
        return None
    if payload.get("stock_code") != symbol:
        raise ProviderError("dart_profile_symbol")
    month = payload.get("acc_mt")
    if not isinstance(month, str) or not re.fullmatch(r"0[1-9]|1[0-2]", month):
        raise ProviderError("dart_profile_fiscal_month")
    return month


async def fetch_dart_page(
    client: httpx.AsyncClient,
    api_key: str,
    symbol: str,
    corp_code: str,
    year: int,
    report: str,
    pace: Callable[[], Awaitable[None]],
) -> ParsedPage | None:
    for division in ("CFS", "OFS"):
        await pace()
        payload, received = await get_json(
            client,
            DART_URL,
            crtfc_key=api_key,
            corp_code=corp_code,
            bsns_year=year,
            reprt_code=report,
            fs_div=division,
        )
        if _dart_status(payload) == "013":
            continue
        rows = payload.get("list")
        if (
            not isinstance(rows, list)
            or not rows
            or any(
                not isinstance(row, dict)
                or row.get("corp_code") != corp_code
                or row.get("bsns_year") != str(year)
                or row.get("reprt_code") != report
                for row in rows
            )
        ):
            raise ProviderError("dart_response_shape")
        return dart_page(symbol, year, report, division, rows, received)
    return None
