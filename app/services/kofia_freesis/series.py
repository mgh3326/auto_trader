"""The closed list of FreeSIS series this collector reads (hk 8200).

Each series is one FreeSIS statistics screen. Its rows come from
``POST /meta/getMetaDataList.do`` with ``dmSearch`` = ``OBJ_NM`` (the screen's servlet
name from ``/meta/getSrvData.do``) plus the search variables the screen binds:
``tmpV1`` period (``D`` = daily), ``tmpV45``/``tmpV46`` from/to as ``YYYYMMDD``, and the
unit variables. ``tmpV40``/``tmpV41`` are *divisors* (``1`` = 원/주, ``1000000`` = 백만원);
without ``tmpV40`` the amount columns come back NULL. Response columns are positional
``TMPV<n>`` with ``n`` equal to the screen's header number ``H00<n>``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType

SOURCE = "kofia_freesis"


@dataclass(frozen=True)
class ColumnSpec:
    key: str  # response column, e.g. "TMPV2"
    field: str  # our table column
    # First date this column is collected, when the screen's own footnote says so. The
    # provider answers 0 before it; that zero means "not collected", so it is stored NULL.
    known_from: date | None = None


@dataclass(frozen=True)
class SeriesSpec:
    name: str
    service_id: str
    obj_nm: str
    label: str
    table: str
    history_start: date  # earliest date the screen's own footnote documents
    request_params: Mapping[str, str]
    columns: tuple[ColumnSpec, ...]
    # (response key, required value): the market-wide row, e.g. 대차 종목 = "전체".
    scope: tuple[str, str] | None = None


def _cols(*pairs: tuple[str, str]) -> tuple[ColumnSpec, ...]:
    return tuple(ColumnSpec(key, field) for key, field in pairs)


def _since(known_from: date, key: str, field: str) -> ColumnSpec:
    return ColumnSpec(key, field, known_from)


MARKET_FUNDS = SeriesSpec(
    name="market_funds",
    service_id="STATSCU0100000060",
    obj_nm="STATSCU0100000060BO",
    label="증시자금추이",
    table="kofia_market_funds_daily",
    history_start=date(1998, 6, 18),
    request_params=MappingProxyType({"tmpV40": "1"}),
    columns=(
        *_cols(
            ("TMPV2", "investor_deposit_krw"),
            ("TMPV3", "derivatives_deposit_krw"),
            ("TMPV4", "rp_balance_krw"),
            ("TMPV5", "unsettled_receivable_krw"),
        ),
        # Screen footnote: 실제반대매매금액은 2006.4.14 이후.
        _since(date(2006, 4, 14), "TMPV6", "forced_liquidation_krw"),
        _since(date(2006, 4, 14), "TMPV7", "forced_liquidation_ratio_pct"),
    ),
)

CREDIT_BALANCE = SeriesSpec(
    name="credit_balance",
    service_id="STATSCU0100000070",
    obj_nm="STATSCU0100000070BO",
    label="신용공여 잔고 추이",
    table="kofia_credit_balance_daily",
    history_start=date(1998, 7, 1),
    request_params=MappingProxyType({"tmpV40": "1"}),
    columns=(
        *_cols(
            ("TMPV2", "margin_loan_total_krw"),
            ("TMPV3", "margin_loan_kospi_krw"),
        ),
        # Screen footnote: 2002.5.2 이후 유가증권과 코스닥 신용융자가 모두 집계된다.
        _since(date(2002, 5, 2), "TMPV4", "margin_loan_kosdaq_krw"),
        *_cols(
            ("TMPV5", "stock_loan_total_krw"),
            ("TMPV6", "stock_loan_kospi_krw"),
            ("TMPV7", "stock_loan_kosdaq_krw"),
            ("TMPV8", "subscription_loan_krw"),
            ("TMPV9", "securities_collateral_loan_krw"),
        ),
    ),
)

SECURITIES_LENDING = SeriesSpec(
    name="securities_lending",
    service_id="STATSCU0100000140",
    obj_nm="STATSCU0100000140BO",
    label="대차거래추이",
    table="kofia_securities_lending_daily",
    history_start=date(2008, 10, 20),
    request_params=MappingProxyType({"tmpV40": "1", "tmpV41": "1"}),
    columns=_cols(
        ("TMPV3", "execution_shares"),
        ("TMPV4", "repayment_shares"),
        ("TMPV5", "balance_shares"),
        ("TMPV6", "balance_amount_krw"),
    ),
    scope=("TMPV2", "전체"),
)

ALL_SERIES: Mapping[str, SeriesSpec] = MappingProxyType(
    {spec.name: spec for spec in (MARKET_FUNDS, CREDIT_BALANCE, SECURITIES_LENDING)}
)
