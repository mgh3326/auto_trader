"""Pure parsing for Toss AI capture lines (hk 7857).

Fixtures are synthetic lines shaped like the real capture file
(detail/feed/error); DB round trip is CI's.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest

from app.services.toss_ai_signals import parsing as p

pytestmark = pytest.mark.unit


def _detail_body(trace_id: str = "trace-1", code: str = "A005930") -> dict[str, Any]:
    """Real shape: payload wrapped in ``result``, direction an integer (hk 8202)."""
    return {"result": _detail_result(trace_id, code)}


def _detail_result(trace_id: str, code: str) -> dict[str, Any]:
    return {
        "terms": {"agreed": True},
        "signalId": "sig-1",
        "traceId": trace_id,
        "createdAt": "2026-12-01T14:56:42Z",
        "baseDate": "2026-12-01",
        "servingType": "REALTIME",
        "signalDirection": 1,
        "hasRelatedReasoning": True,
        "reasoning": {
            "description": "반도체 업황 개선",
            "issue": {
                "assetName": "삼성전자",
                "assetCode": code,
                "profitLossRate": "2.5%",
                "description": {"data": ["...", "..."]},
            },
            "keywords": ["반도체", "HBM"],
            "news": {
                "data": [
                    {
                        "id": "n1",
                        "source": "news",
                        "agencyName": "연합",
                        "title": "삼성전자 HBM 수주",
                        "createdAt": "2026-12-01T07:00:00+09:00",
                    },
                    {
                        "id": "n1",
                        "source": "news",
                        "agencyName": "연합",
                        "title": "삼성전자 HBM 수주",
                        "createdAt": "2026-12-01T07:00:00+09:00",
                    },
                ]
            },
        },
        "relatedReasoning": {
            "details": [
                {
                    "assetCode": "A000660",
                    "assetName": "SK하이닉스",
                    "relatedStocks": [],
                    "description": {"data": []},
                    "relationship": {"relation": "same_sector"},
                }
            ]
        },
    }


def _feed_body(code: str = "A005930") -> dict[str, Any]:
    return {
        "category": {"type": "급등주", "keywords": ["반도체"]},
        "reasoningSummary": {
            "assetType": "STOCK",
            "assetInfo": {"code": code},
            "profitLossRate": "2.5%",
            "signalDirection": -1,
            "investmentType": "단기",
        },
    }


def _line(kind: str, body: object, **extra: object) -> dict[str, Any]:
    line: dict[str, Any] = {
        "kind": kind,
        "url": "https://api.toss.example/detail?productCode=A005930",
        "status": 200,
        "body": body,
        "received_at": "2026-11-30T23:20:00Z",
    }
    line.update(extra)
    return line


def _materialize(part: p.ParsedSignal) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    assert isinstance(part["trace_id"], str)
    built = p.build_signal(
        part["trace_id"],
        part["received_at"],
        part["detail"],
        part["feed"],
        part["url_product"],
    )
    assert built is not None
    return built


def test_parse_timestamp_z_and_naive() -> None:
    assert p.parse_timestamp("2026-11-30T23:20:00Z") == dt.datetime(
        2026, 11, 30, 23, 20, tzinfo=dt.UTC
    )
    assert p.parse_timestamp("2026-12-01T08:15:00+09:00") == dt.datetime(
        2026,
        12,
        1,
        8,
        15,
        tzinfo=dt.timezone(dt.timedelta(hours=9)),
    )
    assert p.parse_timestamp("2026-11-30T23:20:00") == dt.datetime(
        2026, 11, 30, 23, 20, tzinfo=dt.UTC
    )
    assert p.parse_timestamp("not-a-time") is None
    assert p.parse_timestamp(None) is None


def test_parse_decimal_exact_and_percent() -> None:
    assert p.parse_decimal("2.5%") == Decimal("0.025")
    assert p.parse_decimal("1,234.5") == Decimal("1234.5")
    assert p.parse_decimal(3) == Decimal(3)
    assert p.parse_decimal(0) == Decimal(0)
    # A bare JSON number keeps the scale the provider wrote; a percent string
    # is converted to that same ratio scale exactly once.
    assert p.parse_decimal(2.5) == Decimal("2.5")
    assert p.parse_decimal("2.5") == Decimal("2.5")
    assert p.parse_decimal(0.1) == Decimal("0.1")
    assert p.parse_decimal("") is None


def test_parse_decimal_rejects_non_finite_values() -> None:
    for raw in ("NaN", "sNaN", "Infinity", "-Infinity", float("nan"), float("inf")):
        assert p.parse_decimal(raw) is None


def test_parse_date_reads_provider_base_date() -> None:
    assert p.parse_date("2026-12-01") == dt.date(2026, 12, 1)
    assert p.parse_date("2026-12-01T00:00:00Z") is None
    assert p.parse_date("") is None
    assert p.parse_date(None) is None


def test_map_product_code_kr_us_and_unmapped() -> None:
    assert p.map_product_code("A005930") == ("005930", None)
    assert p.map_product_code("005930") == ("005930", None)
    assert p.map_product_code("BRK.B") == ("BRK.B", None)
    assert p.map_product_code("AAPL") == ("AAPL", None)
    symbol, reason = p.map_product_code("???")
    assert symbol is None and reason is not None
    assert p.map_product_code(None) == (None, "product_code_missing")


def test_detail_line_parses_to_parts() -> None:
    parsed = p.parse_capture_line(_line("detail", _detail_body(), trace_id="trace-1"))
    assert len(parsed["signals"]) == 1
    part = parsed["signals"][0]
    assert part["trace_id"] == "trace-1"
    assert part["signal_id"] == "sig-1"
    assert part["has_detail"] is True
    assert part["feed"] is None


def test_build_signal_materializes_row_and_dedupes_news() -> None:
    parsed = p.parse_capture_line(_line("detail", _detail_body(), trace_id="trace-1"))
    signal, news = _materialize(parsed["signals"][0])
    assert signal["symbol"] == "005930"
    assert signal["symbol_reason"] is None
    assert signal["signal_id"] == "sig-1"
    assert signal["signal_direction"] == "1"
    assert signal["observed_at"] == dt.datetime(2026, 12, 1, 14, 56, 42, tzinfo=dt.UTC)
    assert signal["observed_at_raw"] == "2026-12-01T14:56:42Z"
    assert signal["base_date"] == dt.date(2026, 12, 1)
    assert signal["base_date_raw"] == "2026-12-01"
    assert signal["profit_loss_rate"] == Decimal("0.025")
    assert signal["keywords"] == ["반도체", "HBM"]
    assert signal["source"] == "toss_ai_capture"
    # duplicate news id collapses to one row
    assert [item["news_id"] for item in news] == ["n1"]


def test_raw_issue_and_related_payloads_are_not_kept() -> None:
    """hk 8668: no reader uses the raw payloads, so the parsed row carries None.

    Every other field of the same captured fixture is unchanged.
    """
    parsed = p.parse_capture_line(_line("detail", _detail_body(), trace_id="trace-1"))
    signal, news = _materialize(parsed["signals"][0])
    assert signal["issue_payload"] is None
    assert signal["related_payload"] is None
    assert signal["symbol"] == "005930"
    assert signal["signal_id"] == "sig-1"
    assert signal["signal_direction"] == "1"
    assert signal["profit_loss_rate"] == Decimal("0.025")
    assert signal["keywords"] == ["반도체", "HBM"]
    assert [item["news_id"] for item in news] == ["n1"]


def test_non_text_provider_values_are_dropped_not_stored() -> None:
    body = _detail_body()
    body["result"]["signalId"] = 12345
    body["result"]["servingType"] = {"oops": True}
    parsed = p.parse_capture_line(_line("detail", body, trace_id="trace-types"))
    signal, _ = _materialize(parsed["signals"][0])
    assert signal["signal_id"] is None
    assert signal["serving_type"] is None

    feed_body = _feed_body()
    feed_body["traceId"] = "trace-types"
    feed_body["category"] = {"type": ["not", "text"]}
    feed_body["reasoningSummary"]["investmentType"] = 7
    part = p.parse_capture_line(_line("feed", feed_body))["signals"][0]
    assert part["feed"]["category_type"] == ["not", "text"]
    from_feed = p.build_signal(
        "trace-types", part["received_at"], None, part["feed"], None
    )
    assert from_feed is not None
    assert from_feed[0]["category_type"] is None
    assert from_feed[0]["investment_type"] is None


def test_zero_profit_survives_detail_and_feed_merge() -> None:
    body = _detail_body()
    body["result"]["reasoning"]["issue"]["profitLossRate"] = 0
    parsed = p.parse_capture_line(_line("detail", body, trace_id="trace-1"))
    signal, _ = _materialize(parsed["signals"][0])
    assert signal["profit_loss_rate"] == Decimal(0)


def test_detail_without_product_code_falls_back_to_url() -> None:
    body = _detail_body()
    del body["result"]["reasoning"]["issue"]["assetCode"]
    parsed = p.parse_capture_line(_line("detail", body, trace_id="trace-url"))
    signal, _ = _materialize(parsed["signals"][0])
    assert signal["symbol"] == "005930"


def test_detail_with_unknown_code_keeps_reason() -> None:
    parsed = p.parse_capture_line(
        _line("detail", _detail_body(code="??"), trace_id="trace-x")
    )
    signal, _ = _materialize(parsed["signals"][0])
    assert signal["symbol"] is None
    assert signal["symbol_reason"] is not None


def test_us_detail_maps_to_db_symbol() -> None:
    parsed = p.parse_capture_line(
        _line("detail", _detail_body(code="BRK/B"), trace_id="trace-us")
    )
    signal, _ = _materialize(parsed["signals"][0])
    assert signal["symbol"] == "BRK.B"


def test_feed_only_entry_is_pending_without_trace_id() -> None:
    body = dict(_feed_body())
    body["signalId"] = "sig-feed"
    parsed = p.parse_capture_line(_line("feed", body))
    assert len(parsed["signals"]) == 1
    part = parsed["signals"][0]
    assert part["trace_id"] is None
    assert part["signal_id"] == "sig-feed"
    assert part["has_detail"] is False


def test_feed_without_trace_or_signal_id_is_skipped() -> None:
    parsed = p.parse_capture_line(_line("feed", _feed_body()))
    assert parsed["signals"] == []


def test_signal_id_is_never_used_as_trace_id() -> None:
    body = dict(_feed_body())
    body["signalId"] = "sig-only"
    parsed = p.parse_capture_line(_line("feed", body))
    assert all(part["trace_id"] != "sig-only" for part in parsed["signals"])


def test_unparseable_body_and_time_are_skipped() -> None:
    assert p.parse_capture_line(_line("detail", "{oops", trace_id="t")) == {
        "signals": [],
        "news": [],
        "received_at": p.parse_timestamp("2026-11-30T23:20:00Z"),
    }
    line = _line("detail", _detail_body(), trace_id="t")
    line["received_at"] = "yesterday"
    assert p.parse_capture_line(line)["signals"] == []


def test_real_shaped_detail_line_is_unwrapped_without_line_trace_id() -> None:
    """Real lines carry no top-level ``trace_id``; it lives in ``body.result``."""
    line = _line("detail", _detail_body("trace-real"))
    assert "trace_id" not in line
    part = p.parse_capture_line(line)["signals"][0]
    assert part["trace_id"] == "trace-real"
    assert part["signal_id"] == "sig-1"
    signal, news = _materialize(part)
    assert signal["trace_id"] == "trace-real"
    assert signal["base_date"] == dt.date(2026, 12, 1)
    assert signal["signal_direction"] == "1"
    assert signal["observed_at"] == dt.datetime(2026, 12, 1, 14, 56, 42, tzinfo=dt.UTC)
    assert signal["product_code"] == "A005930"
    assert signal["symbol"] == "005930"
    assert [item["news_id"] for item in news] == ["n1"]


def test_negative_integer_direction_is_stored_as_text() -> None:
    body = _detail_body("trace-neg")
    body["result"]["signalDirection"] = -1
    part = p.parse_capture_line(_line("detail", body))["signals"][0]
    signal, _ = _materialize(part)
    assert signal["signal_direction"] == "-1"


def test_boolean_direction_is_not_a_direction() -> None:
    body = _detail_body("trace-bool")
    body["result"]["signalDirection"] = True
    part = p.parse_capture_line(_line("detail", body))["signals"][0]
    signal, _ = _materialize(part)
    assert signal["signal_direction"] is None


def test_feed_200_with_result_wrapper_parses_entries() -> None:
    entry = dict(_feed_body())
    entry["traceId"] = "trace-feed"
    entry["signalId"] = "sig-feed"
    for body in (
        {"result": entry},
        {"result": [entry]},
        {"result": {"items": [entry]}},
    ):
        part = p.parse_capture_line(_line("feed", body))["signals"][0]
        assert part["trace_id"] == "trace-feed"
        assert part["signal_id"] == "sig-feed"
        assert part["feed"]["signal_direction"] == -1
        assert part["feed"]["category_type"] == "급등주"
        built = p.build_signal(
            "trace-feed", part["received_at"], None, part["feed"], None
        )
        assert built is not None
        assert built[0]["signal_direction"] == "-1"
        assert built[0]["category_type"] == "급등주"


def test_feed_403_error_body_yields_no_signals() -> None:
    line = _line("feed", None, status=403, error="forbidden")
    line.pop("body")
    assert p.parse_capture_line(line)["signals"] == []
    line = _line("feed", {"error": {"code": "FORBIDDEN"}}, status=403)
    assert p.parse_capture_line(line)["signals"] == []
