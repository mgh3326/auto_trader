"""Pure parsing for Toss AI capture lines (hk 7857).

Capture lines (one JSON object per line) look like::

    {"kind": "feed"|"detail", "url": ..., "status": ..., "body"|"error": ...,
     "trace_id": ... (detail), "received_at": "<UTC ISO>"}

Detail bodies carry ``signalId``/``traceId``/``createdAt``/``baseDate``/
``servingType``/``signalDirection`` plus ``reasoning`` (description, issue,
keywords, news) and ``relatedReasoning``. Feed bodies carry
``category`` and ``reasoningSummary``. This module never touches the network,
the database, or the clock: every timestamp comes from the line itself.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, TypedDict

from app.core.symbol import KR_SHORT_CODE, to_db_symbol

SOURCE = "toss_ai_capture"

_US_SYMBOL = re.compile(r"^[A-Z][A-Z0-9]{0,9}(\.[A-Z0-9]{1,4})?$")
_A_PREFIXED_KR = re.compile(r"^A([0-9A-Z]{6})$")
_PRODUCT_CODE_QUERY = re.compile(r"[?&](?:productCode|product_code)=([^&#]*)")


def parse_timestamp(raw: Any) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp; naive values are read as UTC (capture writes UTC)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        if text.endswith(("Z", "z")):
            parsed = dt.datetime.fromisoformat(text[:-1] + "+00:00")
        else:
            parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed


def parse_decimal(raw: Any) -> Decimal | None:
    """Parse an exact decimal; percent strings are divided by 100. Never float."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int,)):
        return Decimal(raw)
    if isinstance(raw, float):
        return None
    if isinstance(raw, Decimal):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip().replace(",", "")
    if not text:
        return None
    percent = text.endswith("%")
    if percent:
        text = text[:-1].strip()
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if percent:
        value = value / Decimal(100)
    return value


def map_product_code(product_code: Any) -> tuple[str | None, str | None]:
    """Map a Toss product code to our symbol.

    KR 6-digit codes (with or without the ``A`` prefix) map to the KR symbol;
    anything else is normalized with :func:`to_db_symbol` and accepted when it
    matches the US DB dot-symbol shape. Unmapped codes keep a reason and are
    never guessed.
    """
    if not isinstance(product_code, str) or not product_code.strip():
        return None, "product_code_missing"
    code = product_code.strip().upper()
    short: str | None = None
    if KR_SHORT_CODE.fullmatch(code) is not None:
        short = code
    else:
        prefixed = _A_PREFIXED_KR.fullmatch(code)
        if prefixed is not None:
            short = prefixed.group(1)
    if short is not None:
        return short, None
    normalized = to_db_symbol(code)
    if ("." in normalized or "-" in code or "/" in code) and _US_SYMBOL.fullmatch(
        normalized
    ) is not None:
        return normalized, None
    if re.fullmatch(r"[A-Z]{1,5}", normalized) is not None:
        return normalized, None
    return None, f"unmapped_product_code:{product_code.strip()}"


def product_code_from_url(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    match = _PRODUCT_CODE_QUERY.search(url)
    return match.group(1) if match else None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _nested_entries(body: Any) -> list[dict[str, Any]]:
    """Find candidate per-signal entries inside a feed body."""
    if isinstance(body, list):
        return [item for item in body if isinstance(item, dict)]
    if not isinstance(body, dict):
        return []
    for key in ("signals", "items", "data", "list"):
        nested = body.get(key)
        if (
            isinstance(nested, list)
            and nested
            and all(isinstance(item, dict) for item in nested)
        ):
            return list(nested)
    if any(key in body for key in ("signalId", "traceId", "assetInfo", "reasoning")):
        return [body]
    return []


def _feed_entry(entry: dict[str, Any]) -> dict[str, Any]:
    category = _as_dict(entry.get("category"))
    summary = _as_dict(entry.get("reasoningSummary"))
    asset_info = _as_dict(summary.get("assetInfo"))
    return {
        "trace_id": entry.get("traceId") or entry.get("trace_id"),
        "signal_id": entry.get("signalId") or entry.get("signal_id"),
        "product_code": (
            asset_info.get("code")
            or entry.get("productCode")
            or entry.get("product_code")
        ),
        "asset_type": summary.get("assetType") or entry.get("assetType"),
        "signal_direction": summary.get("signalDirection")
        or entry.get("signalDirection"),
        "category_type": category.get("type"),
        "category_keywords": category.get("keywords"),
        "investment_type": summary.get("investmentType"),
        "profit_loss_rate": summary.get("profitLossRate"),
    }


def _detail_entry(body: dict[str, Any]) -> dict[str, Any]:
    reasoning = _as_dict(body.get("reasoning"))
    issue = _as_dict(reasoning.get("issue"))
    description = _as_dict(reasoning.get("description"))
    related = _as_dict(body.get("relatedReasoning"))
    return {
        "trace_id": body.get("traceId") or body.get("trace_id"),
        "signal_id": body.get("signalId") or body.get("signal_id"),
        "product_code": (
            issue.get("assetCode")
            or _as_dict(body.get("issue")).get("assetCode")
            or body.get("productCode")
            or body.get("product_code")
        ),
        "asset_type": body.get("assetType"),
        "signal_direction": body.get("signalDirection"),
        "serving_type": body.get("servingType"),
        "base_date": body.get("baseDate"),
        "provider_created_at_raw": body.get("createdAt"),
        "profit_loss_rate": issue.get("profitLossRate"),
        "reasoning_description": (
            description.get("text")
            if isinstance(description.get("text"), str)
            else (
                reasoning.get("description")
                if isinstance(reasoning.get("description"), str)
                else None
            )
        ),
        "keywords": reasoning.get("keywords"),
        "issue_payload": issue,
        "related_payload": related,
        "news": _as_dict(reasoning.get("news")).get("data"),
    }


def _detail_from_feed_entry(entry: dict[str, Any]) -> dict[str, Any] | None:
    """A feed body may itself carry a full detail-shaped entry."""
    if not isinstance(entry.get("reasoning"), dict):
        return None
    return _detail_entry(entry)


def _news_rows(trace_id: str, news: Any) -> list[dict[str, Any]]:
    if not isinstance(news, list):
        return []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in news:
        if not isinstance(item, dict):
            continue
        news_id = item.get("id")
        if not isinstance(news_id, str) or not news_id or news_id in seen:
            continue
        seen.add(news_id)
        rows.append(
            {
                "trace_id": trace_id,
                "news_id": news_id,
                "news_source": item.get("source"),
                "agency_name": item.get("agencyName"),
                "title": item.get("title"),
                "provider_created_at": parse_timestamp(item.get("createdAt")),
                "provider_created_at_raw": item.get("createdAt"),
            }
        )
    return rows


class ParsedSignal(TypedDict):
    trace_id: str
    signal: dict[str, Any]
    news: list[dict[str, Any]]
    received_at: dt.datetime
    has_detail: bool


class ParsedLine(TypedDict):
    signals: list[ParsedSignal]
    news: list[dict[str, Any]]
    received_at: dt.datetime


def _text_or_none(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _keywords(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, str) and item]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def _build_signal(
    trace_id: str,
    received_at: dt.datetime,
    detail: dict[str, Any] | None,
    feed: dict[str, Any] | None,
    url_product: str | None,
) -> ParsedSignal | None:
    product_code = (
        (detail or {}).get("product_code")
        or (feed or {}).get("product_code")
        or url_product
    )
    if not isinstance(product_code, str) or not product_code.strip():
        return None
    symbol, symbol_reason = map_product_code(product_code)
    created_raw = (detail or {}).get("provider_created_at_raw")
    direction = (detail or {}).get("signal_direction") or (feed or {}).get(
        "signal_direction"
    )
    profit = parse_decimal(
        (detail or {}).get("profit_loss_rate") or (feed or {}).get("profit_loss_rate")
    )
    keywords = _keywords((detail or {}).get("keywords")) or _keywords(
        (feed or {}).get("category_keywords")
    )
    news = _news_rows(trace_id, (detail or {}).get("news"))
    signal: dict[str, Any] = {
        "trace_id": trace_id,
        "signal_id": (detail or {}).get("signal_id") or (feed or {}).get("signal_id"),
        "product_code": product_code.strip(),
        "symbol": symbol,
        "symbol_reason": symbol_reason,
        "asset_type": (feed or {}).get("asset_type")
        or (detail or {}).get("asset_type"),
        "signal_direction": _text_or_none(direction),
        "category_type": (feed or {}).get("category_type"),
        "investment_type": (feed or {}).get("investment_type"),
        "serving_type": (detail or {}).get("serving_type"),
        "base_date": _text_or_none((detail or {}).get("base_date")),
        "provider_created_at": parse_timestamp(created_raw),
        "provider_created_at_raw": created_raw
        if isinstance(created_raw, str)
        else None,
        "profit_loss_rate": profit,
        "reasoning_description": _text_or_none(
            (detail or {}).get("reasoning_description")
        ),
        "keywords": keywords,
        "issue_payload": (detail or {}).get("issue_payload") or {},
        "related_payload": (detail or {}).get("related_payload") or {},
        "first_received_at": received_at,
        "source": SOURCE,
    }
    return {
        "trace_id": trace_id,
        "signal": signal,
        "news": news,
        "received_at": received_at,
        "has_detail": detail is not None,
    }


def parse_capture_line(line: dict[str, Any]) -> ParsedLine:
    """Parse one capture line into per-trace signal rows (pure)."""
    received_at = parse_timestamp(line.get("received_at"))
    if received_at is None:
        return {"signals": [], "news": [], "received_at": line.get("received_at")}
    kind = line.get("kind")
    body = line.get("body")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return {"signals": [], "news": [], "received_at": received_at}
    url_product = product_code_from_url(line.get("url"))
    detail_rows: dict[str, dict[str, Any]] = {}
    feed_rows: dict[str, dict[str, Any]] = {}
    if kind == "detail" and isinstance(body, dict):
        entry = _detail_entry(body)
        trace_id = line.get("trace_id") or entry["trace_id"]
        if isinstance(trace_id, str) and trace_id:
            entry["trace_id"] = trace_id
            if not isinstance(entry["product_code"], str):
                entry["product_code"] = url_product
            detail_rows[trace_id] = entry
    elif kind == "feed":
        for candidate in _nested_entries(body):
            entry = _feed_entry(candidate)
            detail_shape = _detail_from_feed_entry(candidate)
            trace_id = (
                line.get("trace_id")
                or entry["trace_id"]
                or (detail_shape or {}).get("trace_id")
                or (detail_shape or {}).get("signal_id")
            )
            if not isinstance(trace_id, str) or not trace_id:
                continue
            if detail_shape is not None:
                detail_shape["trace_id"] = trace_id
                if not isinstance(detail_shape["product_code"], str):
                    detail_shape["product_code"] = entry["product_code"] or url_product
                detail_rows[trace_id] = detail_shape
            if entry["product_code"] or entry["signal_id"]:
                feed_rows[trace_id] = entry
    signals: list[ParsedSignal] = []
    for trace_id in list(detail_rows) + [
        key for key in feed_rows if key not in detail_rows
    ]:
        built = _build_signal(
            trace_id,
            received_at,
            detail_rows.get(trace_id),
            feed_rows.get(trace_id),
            url_product,
        )
        if built is not None:
            signals.append(built)
    news: list[dict[str, Any]] = [row for parsed in signals for row in parsed["news"]]
    return {"signals": signals, "news": news, "received_at": received_at}
