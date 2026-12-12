"""Quantus public signal board capture."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any
from uuid import uuid4

import httpx

from app.core.symbol import KR_SHORT_CODE, to_db_symbol
from app.services.benchmarks.store import BenchmarkRow, BenchmarkRun
from app.services.kr_signals.store import SignalMarket

_DATA = "https://www.quantus.kr/signal/data"
_SIGNALS = frozenset({"high52", "vol", "rs"})
_MARKETS = frozenset({"KOSPI", "KOSDAQ"})


class InvalidSnapshot(ValueError):
    """Invalid upstream content."""


def _decimal(value: object, unit: str) -> dict[str, str | None]:
    if value is None:
        return {"value": None, "unit": unit}
    if type(value) is not int and not isinstance(value, Decimal):
        raise InvalidSnapshot
    number = Decimal(value)
    if not number.is_finite() or abs(number.adjusted()) > 100:
        raise InvalidSnapshot
    return {"value": format(number, "f"), "unit": unit}


def _values(signal: str, value: Any) -> dict[str, Any]:
    if signal == "rs":
        return {"rs": _decimal(value, "score")}
    if not isinstance(value, dict) or not isinstance(value.get("stage"), str):
        raise InvalidSnapshot
    if signal == "high52":
        return {
            "stage": value["stage"],
            "pct": _decimal(value["pct"], "fraction"),
            "days": _decimal(value["days"], "sessions"),
        }
    if type(value.get("near_high")) is not bool:
        raise InvalidSnapshot
    return {
        "stage": value["stage"],
        "ratio": _decimal(value["ratio"], "x"),
        "near_high": value["near_high"],
    }


def parse_board(
    body: object, signal: str, *, market: SignalMarket = "kr"
) -> tuple[BenchmarkRow, ...]:
    if signal not in _SIGNALS or not isinstance(body, list) or not body:
        raise InvalidSnapshot
    rows: dict[tuple[str, str], BenchmarkRow] = {}
    kr_symbols: set[str] = set()
    country = "COIN" if market == "coin" else "KR"
    for row in body:
        if not isinstance(row, dict) or not isinstance(row.get("country"), str):
            raise InvalidSnapshot
        if row["country"] != country:
            continue
        venue = row["market"]
        if not isinstance(venue, str):
            raise InvalidSnapshot
        if market == "coin":
            raw_code = row["code"]
            pattern = r"KRW-[A-Z0-9]+" if venue == "Upbit" else r"[A-Z0-9]+"
            if not isinstance(raw_code, str) or not re.fullmatch(pattern, raw_code):
                raise InvalidSnapshot
            symbol = raw_code
        else:
            if venue not in _MARKETS:
                continue
            raw_code = row["code"]
            if (
                not isinstance(raw_code, str)
                or len(raw_code) != 7
                or not raw_code.startswith("A")
            ):
                raise InvalidSnapshot
            symbol = to_db_symbol(raw_code[1:])
            if not KR_SHORT_CODE.fullmatch(symbol) or symbol in kr_symbols:
                raise InvalidSnapshot
            kr_symbols.add(symbol)
        key = (venue, symbol)
        if key in rows:
            raise InvalidSnapshot
        rows[key] = BenchmarkRow(
            venue, symbol, raw_code, None, _values(signal, row[signal])
        )
    if not rows and market == "kr":
        raise InvalidSnapshot
    return tuple(rows.values())


async def fetch_signals(
    client: httpx.AsyncClient, signal: str, day: date, *, market: SignalMarket = "kr"
) -> BenchmarkRun:
    """Capture the versioned hot board with the KR close date and publication timestamps."""
    evidence: dict[str, Any] = {}
    parameters = {"board": "hot", "country": "KR", "markets": sorted(_MARKETS)}
    country = "COIN" if market == "coin" else "KR"
    if market == "coin":
        parameters = {"board": "hot", "country": country, "market": market}
    failure = None
    rows = ()
    close_date = None
    try:
        meta_response = await client.get(f"{_DATA}/meta.json")
        meta_response.raise_for_status()
        meta = json.loads(meta_response.content, parse_float=Decimal)
        if meta["schema"] != 6 or meta["signal_spec_version"] != 1:
            raise InvalidSnapshot
        close_date = date.fromisoformat(meta["close_dates"][country])
        generated = datetime.strptime(meta["generated_at"], "%Y-%m-%d %H:%M")
        version = generated.strftime("%Y%m%d%H%M")
        evidence.update(
            {f"{market}_close_date": close_date.isoformat()},
            generated_at=generated.isoformat(timespec="minutes"),
            signal_spec_version=1,
            board_version=version,
        )
        if market == "coin":
            breadth = meta["breadth"]["COIN"]
            if type(breadth["n"]) is not int or breadth["n"] < 0:
                raise InvalidSnapshot
            evidence["breadth"] = {
                "n": breadth["n"],
                "above200": _decimal(breadth["above200"], "%"),
                "adv": _decimal(breadth["adv"], "%"),
                "t": _decimal(breadth.get("t"), "%"),
            }
        if close_date != day:
            failure = "session_mismatch"
        else:
            client.cookies.clear()
            board_response = await client.get(
                f"{_DATA}/board_hot.json", params={"v": version}
            )
            board_response.raise_for_status()
            meta_modified = parsedate_to_datetime(
                meta_response.headers["Last-Modified"]
            )
            board_modified = parsedate_to_datetime(
                board_response.headers["Last-Modified"]
            )
            evidence.update(
                meta_last_modified=meta_modified.isoformat(),
                board_last_modified=board_modified.isoformat(),
            )
            # The observed versioned publication timestamps were adjacent.
            if (
                meta_modified.tzinfo is None
                or board_modified.tzinfo is None
                or abs((board_modified - meta_modified).total_seconds()) > 1
            ):
                failure = "publication_mismatch"
            else:
                rows = parse_board(
                    json.loads(board_response.content, parse_float=Decimal),
                    signal,
                    market=market,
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
        run_id=uuid4(),
        provider="quantus_signals",
        preset=signal,
        day=day,
        fetched_at=datetime.now(UTC),
        parameters=parameters,
        evidence=evidence,
        status="session_mismatch"
        if failure == "session_mismatch"
        else "failed"
        if failure
        else "partial",
        rows=rows,
        truncated=failure is None,
        failure_reason=failure,
        session=close_date,
    )
