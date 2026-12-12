"""Capture KR screener results with provider-specific session evidence."""

from __future__ import annotations

import json
import operator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from numbers import Real
from typing import Any
from uuid import uuid4

import httpx
import pandas as pd
from tvscreener import CryptoField, Market, StockField
from tvscreener.filter import ConditionGroup

from app.core.symbol import KR_SHORT_CODE, to_db_symbol
from app.core.timezone import KST
from app.services.benchmarks.quantus import _DATA, InvalidSnapshot, _decimal
from app.services.benchmarks.store import BenchmarkRow, BenchmarkRun, BenchmarkStatus
from app.services.kr_screener.catalog import Preset
from app.services.market_events.session_calendar import regular_session_bounds
from app.services.tvscreener_retry import TvScreenerError, TvScreenerRateLimitError
from app.services.tvscreener_service import TvScreenerService, _normalize_column_name
from app.services.upbit_krw_strategy.universe import exclusion_reason

_PAGE_SIZE = 50
_MARKETS = {"KOSPI", "KOSDAQ"}
_QUANTUS_RUN = "https://www.quantus.kr/signal/api/screener/run"
_TV_FIELDS = {
    "price": (StockField.PRICE, "KRW"),
    "market_cap": (StockField.MARKET_CAPITALIZATION, "KRW"),
    "per": (StockField.PRICE_TO_EARNINGS_RATIO_TTM, "x"),
    "pbr": (StockField.PRICE_TO_BOOK_MRQ, "x"),
    "roe": (StockField.RETURN_ON_EQUITY_TTM, "%"),
    "dividend_yield": (StockField.DIVIDEND_YIELD_FORWARD, "%"),
    "ret_1d": (StockField.CHANGE_PERCENT, "%"),
    "rsi": (StockField.RELATIVE_STRENGTH_INDEX_14, "score"),
}
_QUANTUS_UNITS = {
    **{name: unit for name, (_, unit) in _TV_FIELDS.items()},
    "amount": "100m KRW",
    "shares": "shares",
    "vol_ratio": "x",
}
_CONDITIONS = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "eq": operator.eq,
}


def _wire_value(value: object) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def preset_parameters(preset: Preset) -> dict[str, Any]:
    return {
        "filters": [
            {"metric": rule.metric, "op": rule.op, "value": _wire_value(rule.value)}
            for rule in preset.filters
        ],
        "sort_by": preset.sort_metric,
        "sort_dir": "desc" if preset.descending else "asc",
        "preset_version": preset.version,
    }


def tv_supported(preset: Preset) -> bool:
    return all(metric in _TV_FIELDS for metric in preset.metrics)


def _symbol(code: str) -> str:
    symbol = to_db_symbol(code)
    if KR_SHORT_CODE.fullmatch(symbol) is None:
        raise InvalidSnapshot
    return symbol


def _metrics(record: dict, units: dict[str, str]) -> dict[str, Any]:
    values = {}
    for key, unit in units.items():
        value = record[key]
        if value is None or isinstance(value, (bool, str)):
            values[key] = {"value": value, "unit": unit}
        else:
            values[key] = _decimal(value, unit)
    return values


async def fetch_quantus_screener(
    client: httpx.AsyncClient, preset: str, day: date, parameters: dict[str, Any]
) -> BenchmarkRun:
    evidence: dict[str, Any] = {"session_basis": "quantus_meta_close_date"}
    wire = {
        "country": "KR",
        "view": "overview",
        "page": 1,
        "page_size": _PAGE_SIZE,
        **{key: parameters[key] for key in ("filters", "sort_by", "sort_dir")},
    }
    session = None
    failure = None
    rows = ()
    total = None
    truncated = False
    try:
        meta = await client.get(f"{_DATA}/meta.json")
        meta.raise_for_status()
        session = date.fromisoformat(meta.json()["close_dates"]["KR"])
        evidence["kr_close_date"] = session.isoformat()
        if session != day:
            failure = "session_mismatch"
        else:
            client.cookies.clear()
            response = await client.post(_QUANTUS_RUN, json=wire)
            response.raise_for_status()
            payload = json.loads(response.content, parse_float=Decimal)
            rows, total, truncated = _quantus_rows(payload, wire)
            evidence.update(
                locked=payload["locked"],
                result_cap=payload["result_cap"],
                universe_size=payload["universe_size"],
            )
    except httpx.HTTPStatusError as exc:
        failure = (
            "rate_limited" if exc.response.status_code == 429 else "upstream_http_error"
        )
    except httpx.RequestError:
        failure = "upstream_unavailable"
    except (KeyError, TypeError, ValueError):
        failure = "invalid_upstream_schema"
    return BenchmarkRun(
        uuid4(),
        "quantus_screener",
        preset,
        day,
        datetime.now(UTC),
        {**wire, **parameters},
        evidence,
        _status(failure, truncated),
        rows=rows,
        total=total,
        truncated=truncated,
        failure_reason=failure,
        session=session,
    )


def _quantus_rows(
    payload: dict, wire: dict
) -> tuple[tuple[BenchmarkRow, ...], int, bool]:
    total, stocks = payload["total"], payload["stocks"]
    if (
        payload["country"] != "KR"
        or payload["page"] != 1
        or payload["page_size"] != _PAGE_SIZE
        or type(total) is not int
        or total < 0
        or not isinstance(stocks, list)
        or not 0 <= len(stocks) <= min(total, _PAGE_SIZE)
        or type(payload["locked"]) is not bool
        or type(payload["universe_size"]) is not int
        or (
            payload["result_cap"] is not None and type(payload["result_cap"]) is not int
        )
    ):
        raise InvalidSnapshot
    selected = {wire["sort_by"], *(rule["metric"] for rule in wire["filters"])}
    units = {
        key: _QUANTUS_UNITS.get(key, "provider_unit_unspecified") for key in selected
    }
    rows = []
    for rank, stock in enumerate(stocks, 1):
        code, venue = stock["ticker"], stock["exchange"]
        if stock["country"] not in ("KR", "Korea") or venue not in _MARKETS:
            raise InvalidSnapshot
        rows.append(
            BenchmarkRow(
                venue,
                _symbol(code.removeprefix("A")),
                code,
                rank,
                _metrics(stock, units),
            )
        )
    _check_duplicates(rows)
    return tuple(rows), total, len(rows) < total or payload["locked"]


def _check_duplicates(rows: list[BenchmarkRow]) -> None:
    if len({row.symbol for row in rows}) != len(rows):
        raise InvalidSnapshot


def _status(failure: str | None, partial: bool) -> BenchmarkStatus:
    if failure == "session_mismatch":
        return "session_mismatch"
    if failure:
        return "failed"
    return "partial" if partial else "complete"


async def fetch_tradingview(preset: Preset, day: date) -> BenchmarkRun:
    rules = [
        _CONDITIONS[rule.op](_TV_FIELDS[rule.metric][0], _wire_value(rule.value))
        for rule in preset.filters
    ]
    venue_filter = StockField.IS_SYMBOL_PRIMARY_LISTING == True  # noqa: E712
    stock_filter = StockField.TYPE == "stock"
    fields = [_TV_FIELDS[key][0] for key in preset.metrics]
    rows = ()
    failure = None
    session = None
    evidence: dict[str, Any] = {"session_basis": "fetched_after_close"}
    fetched_at = datetime.now(UTC)
    try:
        frame = await TvScreenerService(max_retries=1, timeout=35).query_stock_screener(
            fields,
            where_clause=ConditionGroup("and", [venue_filter, stock_filter, *rules]),
            sort_by=_TV_FIELDS[preset.sort_metric][0],
            ascending=not preset.descending,
            limit=_PAGE_SIZE,
            markets=[Market.KOREA],
        )
        fetched_at = datetime.now(UTC)
        received_day = fetched_at.astimezone(KST).date()
        bounds = regular_session_bounds("kr", received_day)
        if bounds is not None and fetched_at >= bounds[1]:
            session = received_day
            evidence["regular_close_at"] = bounds[1].isoformat()
        if session is not None and session != day:
            failure = "session_mismatch"
        else:
            rows = _tradingview_rows(frame, preset)
    except TvScreenerError as exc:
        cause = exc.__cause__
        failure = (
            "rate_limited"
            if isinstance(exc, TvScreenerRateLimitError)
            or (cause is not None and str(cause).startswith("Error: 429:"))
            else "invalid_upstream_schema"
            if isinstance(cause, (KeyError, TypeError, ValueError))
            else "upstream_unavailable"
        )
    except (KeyError, TypeError, ValueError):
        failure = "invalid_upstream_schema"
    return BenchmarkRun(
        uuid4(),
        "tradingview_screener",
        preset.id,
        day,
        fetched_at,
        preset_parameters(preset),
        evidence,
        _status(failure, True),
        rows=rows,
        truncated=failure is None and len(rows) >= _PAGE_SIZE,
        failure_reason=failure,
        session=session,
    )


def _tradingview_rows(frame: pd.DataFrame, preset: Preset) -> tuple[BenchmarkRow, ...]:
    source = {
        key: (_normalize_column_name(field.label), unit)
        for key in preset.metrics
        for field, unit in [_TV_FIELDS[key]]
    }
    if len(frame) > _PAGE_SIZE or not {
        "symbol",
        *(column for column, _ in source.values()),
    } <= set(frame):
        raise InvalidSnapshot
    rows = []
    for rank, stock in enumerate(frame.to_dict("records"), 1):
        code = stock["symbol"]
        venue, sep, ticker = code.partition(":")
        if not sep or venue not in {"KRX", *_MARKETS}:
            raise InvalidSnapshot
        values = {}
        for key, (column, unit) in source.items():
            raw = stock[column]
            if not pd.isna(raw) and (
                not isinstance(raw, Real) or isinstance(raw, bool)
            ):
                raise InvalidSnapshot
            values[key] = (
                {"value": None, "unit": unit}
                if pd.isna(raw)
                else _decimal(Decimal(str(raw)), unit)
            )
        rows.append(BenchmarkRow(venue, _symbol(ticker), code, rank, values))
    _check_duplicates(rows)
    return tuple(rows)


COIN_TV_FIELDS = {
    "high52": (
        CryptoField.PRICE_52_WEEK_HIGH_DATE,
        (
            ("price", CryptoField.PRICE, "KRW"),
            ("high52", CryptoField.WEEK_HIGH_52, "KRW"),
        ),
    ),
    "vol": (
        CryptoField.RELATIVE_VOLUME,
        (("relative_volume_10d", CryptoField.RELATIVE_VOLUME, "x"),),
    ),
    "rs": (
        CryptoField.MONTH_PERFORMANCE_3,
        (("return_3m", CryptoField.MONTH_PERFORMANCE_3, "%"),),
    ),
}


async def fetch_tradingview_coin(preset: str, day: date) -> BenchmarkRun:
    """Capture a live proxy board against the latest closed UTC reference day."""
    sort, fields = COIN_TV_FIELDS[preset]
    fetched_at = datetime.now(UTC)
    session = fetched_at.date() - timedelta(days=1)
    rows = ()
    failure = "session_mismatch" if day != session else None
    truncated = False
    if failure is None:
        try:
            frame = await TvScreenerService(
                max_retries=1, timeout=35
            ).query_crypto_screener(
                [field for _, field, _ in fields],
                where_clause=[
                    CryptoField.EXCHANGE == "UPBIT",
                    CryptoField.CURRENCY == "KRW",
                ],
                sort_by=sort,
                ascending=False,
                limit=_PAGE_SIZE,
            )
            fetched_at = datetime.now(UTC)
            session = fetched_at.date() - timedelta(days=1)
            if session != day:
                failure = "session_mismatch"
            else:
                rows = _coin_tv_rows(frame, fields)
                truncated = len(frame) >= _PAGE_SIZE
        except TvScreenerRateLimitError:
            failure = "rate_limited"
        except TvScreenerError:
            failure = "upstream_unavailable"
        except (KeyError, TypeError, ValueError):
            failure = "invalid_upstream_schema"
    return BenchmarkRun(
        uuid4(),
        "tradingview_screener",
        preset,
        day,
        fetched_at,
        {"market": "coin", "exchange": "UPBIT", "quote": "KRW", "sort_by": sort.name},
        {
            "session_basis": "latest_closed_utc_reference",
            "exchange_basis": "Upbit KRW spot",
            "observation_basis": "live_screener_proxy",
        },
        _status(failure, True),
        rows=rows,
        truncated=truncated,
        failure_reason=failure,
        session=session,
    )


def _coin_tv_rows(
    frame: pd.DataFrame, fields: tuple[tuple[str, CryptoField, str], ...]
) -> tuple[BenchmarkRow, ...]:
    if frame.empty:
        return ()
    if len(frame) > _PAGE_SIZE:
        raise InvalidSnapshot
    rows = []
    for rank, record in enumerate(frame.to_dict("records"), 1):
        raw = record["symbol"]
        if not isinstance(raw, str) or not raw.startswith("UPBIT:"):
            raise InvalidSnapshot
        ticker = raw.removeprefix("UPBIT:")
        base = ticker.removesuffix("KRW")
        if (
            base == ticker
            or not base.isascii()
            or not base.isalnum()
            or base != base.upper()
        ):
            raise InvalidSnapshot
        if exclusion_reason(base) == "stable_list":
            continue
        values = {}
        for key, field, unit in fields:
            value = record[_normalize_column_name(field.label)]
            if not pd.isna(value) and (
                not isinstance(value, Real) or isinstance(value, bool)
            ):
                raise InvalidSnapshot
            values[key] = _decimal(
                None if pd.isna(value) else Decimal(str(value)), unit
            )
        rows.append(BenchmarkRow("Upbit", f"KRW-{base}", raw, rank, values))
    _check_duplicates(rows)
    return tuple(rows)
