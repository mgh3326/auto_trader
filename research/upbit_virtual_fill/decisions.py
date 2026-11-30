"""Decision file loader (hk 7591).

The file is a JSON object ``{"decisions": [...]}``. Every decimal is a JSON
string, so no float reaches a price or a quantity. Timestamps are ISO 8601 with
an explicit offset.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from research.upbit_virtual_fill.model import Decision, Holdings

_MARKET = re.compile(r"^KRW-[A-Z0-9]{1,20}$")


class DecisionFileError(ValueError):
    """Malformed decision file. The message names the field, never a value."""


def _decimal(raw: Mapping[str, Any], key: str, where: str) -> Decimal:
    value = raw.get(key)
    if not isinstance(value, str):
        raise DecisionFileError(f"{where}: {key} must be a decimal string")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise DecisionFileError(f"{where}: {key} is not a decimal") from exc
    if not parsed.is_finite():
        raise DecisionFileError(f"{where}: {key} is not finite")
    return parsed


def _timestamp(raw: Mapping[str, Any], key: str, where: str) -> datetime:
    value = raw.get(key)
    if not isinstance(value, str):
        raise DecisionFileError(f"{where}: {key} must be an ISO 8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise DecisionFileError(f"{where}: {key} is not ISO 8601") from exc
    if parsed.tzinfo is None:
        raise DecisionFileError(f"{where}: {key} needs an explicit offset")
    return parsed


def _holdings(raw: Any, where: str) -> Holdings | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise DecisionFileError(f"{where}: holdings must be an object")
    source = raw.get("source")
    if not isinstance(source, str) or not source:
        raise DecisionFileError(f"{where}: holdings.source must be a non-empty string")
    return Holdings(
        quantity=_decimal(raw, "quantity", f"{where}.holdings"),
        confirmed_at=_timestamp(raw, "confirmed_at", f"{where}.holdings"),
        source=source,
    )


def parse_decisions(payload: Any) -> list[Decision]:
    if not isinstance(payload, Mapping) or not isinstance(
        payload.get("decisions"), list
    ):
        raise DecisionFileError("top level must be an object with a decisions list")
    seen: set[str] = set()
    out: list[Decision] = []
    for index, raw in enumerate(payload["decisions"]):
        where = f"decisions[{index}]"
        if not isinstance(raw, Mapping):
            raise DecisionFileError(f"{where}: must be an object")
        decision_id = raw.get("id")
        if not isinstance(decision_id, str) or not decision_id.strip():
            raise DecisionFileError(f"{where}: id must be a non-empty string")
        if decision_id in seen:
            raise DecisionFileError(f"{where}: duplicate id")
        seen.add(decision_id)
        market = raw.get("market")
        if not isinstance(market, str) or not _MARKET.fullmatch(market):
            raise DecisionFileError(f"{where}: market must look like KRW-BTC")
        side = raw.get("side")
        if side not in ("buy", "sell"):
            raise DecisionFileError(f"{where}: side must be buy or sell")
        available = None
        if side == "buy":
            available = _decimal(raw, "available_krw", where)
        out.append(
            Decision(
                decision_id=decision_id,
                market=market,
                side=side,
                decided_at=_timestamp(raw, "decided_at", where),
                limit_price=_decimal(raw, "limit_price", where),
                quantity=_decimal(raw, "quantity", where),
                available_krw=available,
                holdings=_holdings(raw.get("holdings"), where),
            )
        )
    return out


def load_decisions(path: Path) -> list[Decision]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DecisionFileError(
            f"cannot read decision file: {type(exc).__name__}"
        ) from exc
    return parse_decisions(payload)
