"""Parser contract for Naver trendProgram pages (hk 8035); recorded fixtures, no network."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.kr_program_trading.client import ProgramFetchError
from app.services.kr_program_trading.rows import parse_page, payload_digest

pytestmark = pytest.mark.unit
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kr_program_trading"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def _daily_page(bizdate: date = date(2026, 12, 1)):
    return parse_page(
        _load("trend_program_date_krx_kospi_20261201.json"),
        market="KOSPI",
        venue="KRX",
        bizdate=bizdate,
        period_type="DATE",
    )


def test_recorded_daily_page_keeps_only_the_requested_bizdate_exactly() -> None:
    page = _daily_page()
    assert page.rows_seen == 30
    assert page.other_dates == 29
    assert page.rejected == {}
    assert len(page.observations) == 1
    observation = page.observations[0]
    assert observation.period_type == "DATE"
    assert observation.time_bucket == ""
    assert observation.values["arb_buy_amount"] == Decimal("232405276998")
    assert observation.values["arb_sell_amount"] == Decimal("222618788135")
    assert observation.values["arb_net_amount"] == Decimal("9786488863")
    assert observation.values["nonarb_net_amount"] == Decimal("133411481625")
    assert observation.values["total_net_amount"] == Decimal("143197970488")
    assert page.oldest_bizdate == date(2026, 10, 21)


def test_older_bizdate_on_the_same_recorded_page_is_read_from_its_own_row() -> None:
    page = _daily_page(date(2026, 11, 30))
    assert len(page.observations) == 1
    assert page.observations[0].values["total_net_amount"] == Decimal("2217919036949")


def test_time_page_rejects_malformed_rows_and_keeps_the_rest() -> None:
    page = parse_page(
        _load("trend_program_time_synthetic.json"),
        market="KOSPI",
        venue="KRX",
        bizdate=date(2026, 12, 1),
        period_type="TIME",
    )
    assert [o.time_bucket for o in page.observations] == ["090000", "093000"]
    assert page.rejected == {
        "net_inconsistent:arbitrage": 1,
        "time_missing_or_invalid": 1,
    }
    assert page.other_dates == 1
    assert all(o.period_type == "TIME" for o in page.observations)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("diffBuyAmt", 1.5, "field_invalid:diffBuyAmt"),
        ("diffBuyAmt", True, "field_invalid:diffBuyAmt"),
        ("biDiffSellAmt", "NaN", "field_invalid:biDiffSellAmt"),
        ("totalDiffBuyAmt", "", "field_invalid:totalDiffBuyAmt"),
        ("totalDiffSellAmt", "abc", "field_invalid:totalDiffSellAmt"),
    ],
)
def test_non_exact_or_non_finite_values_reject_the_row(field, value, reason) -> None:
    payload = _load("trend_program_date_krx_kospi_20261201.json")
    payload["content"][0][field] = value
    page = parse_page(
        payload,
        market="KOSPI",
        venue="KRX",
        bizdate=date(2026, 12, 1),
        period_type="DATE",
    )
    assert page.observations == []
    assert page.rejected == {reason: 1}


def test_missing_provider_field_is_rejected_not_zero_filled() -> None:
    payload = _load("trend_program_date_krx_kospi_20261201.json")
    del payload["content"][0]["biDiffPureBuyAmt"]
    page = parse_page(
        payload,
        market="KOSPI",
        venue="KRX",
        bizdate=date(2026, 12, 1),
        period_type="DATE",
    )
    assert page.observations == []
    assert page.rejected == {"field_missing:biDiffPureBuyAmt": 1}


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"no_content": []},
        {"content": "not-a-list"},
        {"content": ["not-an-object"]},
        {"content": [{"bizdate": "2026-12-01"}]},
        {"content": [{"bizdate": "20261301"}]},
    ],
)
def test_structural_faults_refuse_the_whole_page(payload) -> None:
    with pytest.raises(ProgramFetchError):
        parse_page(
            payload,
            market="KOSPI",
            venue="KRX",
            bizdate=date(2026, 12, 1),
            period_type="DATE",
        )


@pytest.mark.parametrize("bad_time", ["246000", "096000", "09:30:00", "0930", 930])
def test_invalid_time_buckets_are_rejected(bad_time) -> None:
    payload = {
        "content": [
            {
                "bizdate": "20261201",
                "time": bad_time,
                "diffBuyAmt": "1",
                "diffSellAmt": "0",
                "diffPureBuyAmt": "1",
                "biDiffBuyAmt": "1",
                "biDiffSellAmt": "0",
                "biDiffPureBuyAmt": "1",
                "totalDiffBuyAmt": "2",
                "totalDiffSellAmt": "0",
                "totalDiffPureBuyAmt": "2",
            }
        ]
    }
    page = parse_page(
        payload,
        market="KOSDAQ",
        venue="NXT",
        bizdate=date(2026, 12, 1),
        period_type="TIME",
    )
    assert page.observations == []
    assert page.rejected == {"time_missing_or_invalid": 1}


def test_last_flag_accepts_bool_and_string_forms() -> None:
    base = {"content": []}
    assert (
        parse_page(
            {**base, "last": True},
            market="KOSPI",
            venue="KRX",
            bizdate=date(2026, 12, 1),
            period_type="DATE",
        ).last
        is True
    )
    assert (
        parse_page(
            {**base, "last": "false"},
            market="KOSPI",
            venue="KRX",
            bizdate=date(2026, 12, 1),
            period_type="DATE",
        ).last
        is False
    )
    assert (
        parse_page(
            {**base},
            market="KOSPI",
            venue="KRX",
            bizdate=date(2026, 12, 1),
            period_type="DATE",
        ).last
        is None
    )


def test_digest_is_stable_for_identical_content_and_changes_with_any_value() -> None:
    values = {
        "arb_buy_amount": Decimal("1"),
        "arb_sell_amount": Decimal("0"),
        "arb_net_amount": Decimal("1"),
    }
    key = {
        "market": "KOSPI",
        "venue": "KRX",
        "bizdate": date(2026, 12, 1),
        "period_type": "DATE",
        "time_bucket": "",
    }
    first = payload_digest(values=values, **key)
    assert first == payload_digest(values=dict(values), **key)
    changed = {**values, "arb_net_amount": Decimal("1.0")}
    assert first != payload_digest(values=changed, **key)
    assert len(first) == 64


def test_recorded_time_page_from_the_live_probe_parses_every_row_exactly() -> None:
    payload = _load("trend_program_time_krx_kospi_probe_20261202.json")
    payload.pop("_source", None)
    page = parse_page(
        payload,
        market="KOSPI",
        venue="KRX",
        bizdate=date(2026, 12, 2),
        period_type="TIME",
    )
    assert page.rejected == {}
    assert len(page.observations) == 30
    assert page.observations[0].time_bucket == "100600"
    assert page.observations[0].values["arb_net_amount"] == Decimal("-81955045185")
    assert page.last is False


def test_time_periodtype_ignores_bizdate_so_a_past_request_stores_nothing() -> None:
    """The live probe showed TIME returns the current session whatever bizdate is asked."""
    payload = _load("trend_program_time_krx_kospi_probe_20261202.json")
    payload.pop("_source", None)
    page = parse_page(
        payload,
        market="KOSPI",
        venue="KRX",
        bizdate=date(2026, 12, 1),
        period_type="TIME",
    )
    assert page.observations == []
    assert page.other_dates == 30
