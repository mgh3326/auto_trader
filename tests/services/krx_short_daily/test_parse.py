"""Pure parsing contract for the KRX short-selling screen (hk 7302)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.krx_short_daily.errors import KrxShortMalformedError
from app.services.krx_short_daily.parse import parse_decimal, parse_short_payload
from app.services.krx_short_daily.spec import KST, parse_provider_time

pytestmark = pytest.mark.unit

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "krx_short_daily"
SESSION = date(2026, 11, 25)


def _payload() -> dict:
    return json.loads(
        (FIXTURE_DIR / "synthetic_kospi.json").read_text(encoding="utf-8")
    )


def test_rows_keep_exact_decimals_and_a_reported_zero_stays_zero() -> None:
    parsed = parse_short_payload(_payload(), market="kospi", session_date=SESSION)
    by_symbol = {row["symbol"]: row for row in parsed.rows}

    first = by_symbol["900001"]
    assert first["cvsrtsell_trdvol"] == Decimal("1000")
    assert first["acc_trdval"] == Decimal("200000000")
    assert first["trdvol_wt"] == Decimal("5.00")
    assert first["field_reasons"] == {}

    zero = by_symbol["900002"]
    assert zero["cvsrtsell_trdvol"] == Decimal("0")
    assert zero["cvsrtsell_trdval"] == Decimal("0")
    assert zero["field_reasons"] == {}


def test_missing_or_dash_values_are_null_with_a_closed_reason_never_zero() -> None:
    parsed = parse_short_payload(_payload(), market="kospi", session_date=SESSION)
    row = next(r for r in parsed.rows if r["symbol"] == "90000A")

    assert row["cvsrtsell_trdvol"] is None
    assert row["field_reasons"]["cvsrtsell_trdvol"] == "empty"
    assert row["trdvol_wt"] is None
    assert row["field_reasons"]["trdvol_wt"] == "empty"


def test_uptick_split_that_does_not_add_up_is_flagged_and_kept() -> None:
    parsed = parse_short_payload(_payload(), market="kospi", session_date=SESSION)
    row = next(r for r in parsed.rows if r["symbol"] == "900003")

    assert row["cvsrtsell_trdvol"] == Decimal("1000")
    assert row["uptick_appl_trdvol"] == Decimal("500")
    assert row["field_reasons"]["_uptick_split_vol"] == "sum_mismatch"
    # the value split adds up, so only the volume split is flagged
    assert "_uptick_split_val" not in row["field_reasons"]


def test_duplicate_and_non_short_codes_are_rejected_and_counted() -> None:
    parsed = parse_short_payload(_payload(), market="kospi", session_date=SESSION)

    assert parsed.rejected["duplicate_symbol"] == 1
    assert parsed.rejected["symbol_not_short_code"] == 1
    assert len(parsed.rows) == 4
    assert parsed.provider_rows == 6


def test_provider_time_is_read_as_kst_with_the_12_hour_clock() -> None:
    parsed = parse_short_payload(_payload(), market="kospi", session_date=SESSION)

    assert parsed.provider_observed_at is not None
    assert parsed.provider_observed_at.tzinfo is not None
    assert parsed.provider_observed_at.utcoffset() == KST.utcoffset(None)
    assert parsed.provider_observed_at.hour == 23  # 11 PM
    assert parsed.provider_observed_at.date() == date(2026, 11, 26)
    assert parsed.provider_time_raw == "2026.11.26 PM 11:08:16"


@pytest.mark.parametrize(
    ("raw", "hour"),
    [
        ("2026.11.26 AM 12:00:01", 0),
        ("2026.11.26 PM 12:00:01", 12),
        ("2026.11.26 AM 09:05:00", 9),
    ],
)
def test_twelve_hour_clock_maps_12_am_and_12_pm_correctly(raw: str, hour: int) -> None:
    value, reason = parse_provider_time(raw)
    assert reason is None
    assert value is not None and value.hour == hour


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (None, "missing"),
        ("", "unparsable"),
        ("2026.11.26 XM 11:08:16", "unparsable"),
        ("2026.11.26 PM 13:08:16", "unparsable"),
        ("2026.02.30 AM 01:00:00", "unparsable"),
    ],
)
def test_unexpected_provider_time_shape_is_never_guessed(
    raw: object, reason: str
) -> None:
    value, got = parse_provider_time(raw)
    assert value is None
    assert got == reason


def test_parse_decimal_closed_reasons() -> None:
    assert parse_decimal(" 1,234 ") == (Decimal("1234"), None)
    assert parse_decimal("") == (None, "empty")
    assert parse_decimal("-") == (None, "empty")
    assert parse_decimal(None) == (None, "missing")
    assert parse_decimal("abc") == (None, "unparsable")
    assert parse_decimal("NaN") == (None, "unparsable")
    assert parse_decimal("-5") == (None, "negative")
    assert parse_decimal(True) == (None, "unparsable")


def test_non_object_or_missing_block_is_malformed() -> None:
    with pytest.raises(KrxShortMalformedError):
        parse_short_payload([], market="kospi", session_date=SESSION)
    with pytest.raises(KrxShortMalformedError):
        parse_short_payload({"other": []}, market="kospi", session_date=SESSION)


def test_an_empty_block_parses_to_zero_provider_rows() -> None:
    payload = json.loads(
        (FIXTURE_DIR / "synthetic_empty.json").read_text(encoding="utf-8")
    )
    parsed = parse_short_payload(payload, market="kosdaq", session_date=SESSION)
    assert parsed.rows == []
    assert parsed.provider_rows == 0


def test_unknown_market_is_refused() -> None:
    with pytest.raises(ValueError):
        parse_short_payload(_payload(), market="nasdaq", session_date=SESSION)
