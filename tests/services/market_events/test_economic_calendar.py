"""Pure checks of the tvscreener economic calendar collector (hk 7202).

No network and no database. The fixture is twelve rows from a live anonymous
call to ``tvscreener.get_economic_calendar`` (library 0.8.2) on 2026-11-29, for
2026-11-26..27 across KR/US/CN/JP/EU. Its columns keep the library's names and
its DataFrame conversions (UTC datetimes, float64 values with NaN for absent
ones) are reproduced in ``_library_frame``.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.services.market_events import economic_calendar as ec
from app.services.market_events import expected_sources
from app.services.market_events.taxonomy import SOURCES

pytestmark = pytest.mark.unit

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "tvscreener_economic_calendar"
    / "economic_calendar_2026-11-26_27.json"
)
OBSERVED = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)


def _library_frame(rows: list[dict] | None = None) -> pd.DataFrame:
    """Rebuild the frame ``get_economic_calendar`` returns from fixture JSON.

    ``calendars.py`` parses ``date`` and ``reference_date`` as UTC and leaves
    ``actual``/``forecast``/``previous`` as float64 with NaN when absent.
    """
    data = json.loads(FIXTURE.read_text(encoding="utf-8")) if rows is None else rows
    frame = pd.DataFrame(data)
    frame["date"] = pd.to_datetime(frame["date"], utc=True, format="ISO8601")
    frame["reference_date"] = pd.to_datetime(
        frame["reference_date"], utc=True, format="ISO8601"
    )
    for column in ("actual", "forecast", "previous"):
        frame[column] = frame[column].astype("float64")
    frame["id"] = frame["id"].astype(str)
    return frame


def _rows() -> list[dict]:
    return ec.frame_to_rows(_library_frame())


def _row(title_prefix: str, country: str) -> dict:
    (row,) = [
        r
        for r in _rows()
        if r["country"] == country and str(r["title"]).startswith(title_prefix)
    ]
    return row


# -- normalization -----------------------------------------------------------


def test_fixture_matches_the_library_frame_shape() -> None:
    frame = _library_frame()
    assert list(frame.columns) == [
        "date",
        "country",
        "currency",
        "title",
        "indicator",
        "period",
        "actual",
        "forecast",
        "previous",
        "unit",
        "scale",
        "importance",
        "category",
        "ticker",
        "source",
        "reference_date",
        "id",
    ]
    assert str(frame["date"].dt.tz) == "UTC"
    assert set(frame["country"]) == {"KR", "JP", "EU", "CN", "US"}


def test_korean_rate_decision_normalizes_to_exact_values_and_kst_date() -> None:
    record = ec.normalize_economic_row(
        _row("Interest Rate Decision", "KR"), observed_at=OBSERVED
    )

    assert record.market == "kr"
    assert record.event["source"] == "tradingview_calendar"
    assert record.event["category"] == "economic"
    assert record.event["source_event_id"] == "1001661147101"
    assert record.event["release_time_utc"] == datetime(2026, 11, 26, 1, tzinfo=UTC)
    # 01:00 UTC is 10:00 KST on the same date.
    assert record.partition_date == date(2026, 11, 26)
    assert record.event["event_date"] == date(2026, 11, 26)
    assert record.event["published_precision"] == "minute"
    assert record.event["published_offset"] == "+00:00"
    assert record.event["importance"] == 2  # medium
    assert record.event["status"] == "released"
    assert record.event["symbol"] is None
    assert record.values == {
        "actual": Decimal("3.25"),
        "forecast": Decimal("3.25"),
        "previous": Decimal("3.0"),
    }
    assert record.unit == "%"
    assert record.value_base["missing"] == {}


def test_a_real_zero_actual_is_zero_not_missing() -> None:
    record = ec.normalize_economic_row(
        _row("Tokyo CPI ex All Food and Energy MoM", "JP"), observed_at=OBSERVED
    )
    assert record.values["actual"] == Decimal("0.0")
    assert "actual" not in record.value_base["missing"]
    assert record.value_base["raw"]["actual"] == "0.0"


def test_absent_forecast_is_null_with_a_reason() -> None:
    record = ec.normalize_economic_row(
        _row("Leading Economic Index Final", "JP"), observed_at=OBSERVED
    )
    assert record.values["forecast"] is None
    assert record.value_base["missing"]["forecast"] == ec.REASON_NOT_PROVIDED
    assert record.value_base["raw"]["forecast"] is None
    # A value the provider did send is not in the missing map.
    assert record.values["actual"] == Decimal("-1.5")
    assert "actual" not in record.value_base["missing"]


def test_absent_actual_before_the_release_is_not_released() -> None:
    row = _row("Interest Rate Decision", "KR")
    row["actual"] = float("nan")
    early = ec.normalize_economic_row(
        row, observed_at=datetime(2026, 11, 26, 0, 0, tzinfo=UTC)
    )
    assert early.values["actual"] is None
    assert early.value_base["missing"]["actual"] == ec.REASON_NOT_RELEASED
    assert early.event["status"] == "scheduled"

    after = ec.normalize_economic_row(row, observed_at=OBSERVED)
    assert after.value_base["missing"]["actual"] == ec.REASON_NOT_PROVIDED


def test_missing_ticker_keeps_symbol_empty_and_the_indicator_in_raw_payload() -> None:
    record = ec.normalize_economic_row(
        _row("M3 Money Supply Annual Growth", "EU"), observed_at=OBSERVED
    )
    assert record.event["symbol"] is None
    assert record.event["raw_payload_json"]["ticker"] is None
    assert record.event["raw_payload_json"]["indicator"]


def test_country_maps_to_market_and_keeps_the_country_code() -> None:
    assert ec.market_for_country("KR") == "kr"
    assert ec.market_for_country("US") == "us"
    for country in ("CN", "JP", "EU"):
        assert ec.market_for_country(country) == "global"
    record = ec.normalize_economic_row(
        _row("Foreign Bond Investment", "JP"), observed_at=OBSERVED
    )
    assert record.market == "global"
    assert record.event["country"] == "JP"
    assert record.event["market"] == "global"


def test_importance_tags_map_to_the_integer_the_calendar_reads() -> None:
    low = ec.normalize_economic_row(
        _row("Industrial Profits (YTD) YoY", "CN"), observed_at=OBSERVED
    )
    assert low.event["importance"] == 1
    assert low.event["raw_payload_json"]["importance"] == "low"
    assert ec.IMPORTANCE_RANK["high"] == 3


def test_decimal_conversion_is_exact_and_rejects_non_values() -> None:
    assert ec._decimal_value(423.5) == Decimal("423.5")
    assert ec._decimal_value(-436.7) == Decimal("-436.7")
    assert ec._decimal_value(np.float64(0.0)) == Decimal("0.0")
    assert ec._decimal_value("12.50") == Decimal("12.50")
    assert ec._decimal_value(7) == Decimal("7")
    assert ec._decimal_value(float("nan")) is None
    assert ec._decimal_value(float("inf")) is None
    assert ec._decimal_value("") is None
    assert ec._decimal_value("abc") is None
    assert ec._decimal_value(True) is None
    assert ec._decimal_value(None) is None


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        ({"id": None}, ec.SKIP_NO_PROVIDER_ID),
        ({"title": "  "}, ec.SKIP_NO_TITLE),
        ({"country": None}, ec.SKIP_NO_COUNTRY),
        ({"date": pd.NaT}, ec.SKIP_NO_RELEASE_TIME),
    ],
)
def test_rows_that_cannot_be_placed_are_skipped_with_a_closed_reason(
    patch: dict, reason: str
) -> None:
    row = {**_row("Interest Rate Decision", "KR"), **patch}
    with pytest.raises(ec.EconomicRowSkipped) as excinfo:
        ec.normalize_economic_row(row, observed_at=OBSERVED)
    assert excinfo.value.reason == reason


def test_a_naive_release_time_is_not_trusted() -> None:
    row = {**_row("Interest Rate Decision", "KR"), "date": datetime(2026, 11, 26, 1)}
    with pytest.raises(ec.EconomicRowSkipped) as excinfo:
        ec.normalize_economic_row(row, observed_at=OBSERVED)
    assert excinfo.value.reason == ec.SKIP_NO_RELEASE_TIME


# -- content hash (revision decision) ----------------------------------------


def test_identical_content_has_the_same_hash_regardless_of_observation_time() -> None:
    first = ec.normalize_economic_row(
        _row("Foreign Bond Investment", "JP"), observed_at=OBSERVED
    )
    again = ec.normalize_economic_row(
        _row("Foreign Bond Investment", "JP"),
        observed_at=datetime(2026, 11, 30, tzinfo=UTC),
    )
    assert first.content_hash == again.content_hash


def test_a_value_that_appears_changes_the_hash() -> None:
    row = _row("Interest Rate Decision", "KR")
    row["actual"] = float("nan")
    before = ec.normalize_economic_row(row, observed_at=OBSERVED)
    row["actual"] = 3.25
    after = ec.normalize_economic_row(row, observed_at=OBSERVED)
    assert before.content_hash != after.content_hash
    assert before.content["actual"] is None
    assert after.content["actual"] == "3.25"


# -- first-observed carry-forward --------------------------------------------


def test_first_observed_time_is_carried_forward_and_set_for_new_values() -> None:
    row = _row("Interest Rate Decision", "KR")
    record = ec.normalize_economic_row(row, observed_at=OBSERVED)
    later = datetime(2026, 12, 1, tzinfo=UTC)

    carried = ec.build_value_payload(
        record,
        observed_at=later,
        prior_first_observed={"actual": OBSERVED.isoformat()},
    )
    details = carried["value_details"]["first_observed_at"]
    assert details["actual"] == OBSERVED.isoformat()  # kept from the earlier run
    assert details["forecast"] == later.isoformat()  # first seen now
    assert details["previous"] == later.isoformat()


def test_a_value_still_absent_gets_no_first_observed_time() -> None:
    row = _row("Leading Economic Index Final", "JP")
    record = ec.normalize_economic_row(row, observed_at=OBSERVED)
    payload = ec.build_value_payload(
        record, observed_at=OBSERVED, prior_first_observed={}
    )
    assert "forecast" not in payload["value_details"]["first_observed_at"]
    assert payload["value_details"]["missing"]["forecast"] == ec.REASON_NOT_PROVIDED
    assert payload["actual"] == Decimal("-1.5")
    assert payload["unit"] is None


# -- collection and window ---------------------------------------------------


def _fake_fetch(rows: list[dict]):
    calls: list[tuple] = []

    async def fetch(from_date, to_date, countries):
        calls.append((from_date, to_date, tuple(countries)))
        return rows

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


@pytest.mark.asyncio
async def test_collection_keeps_the_kst_window_and_the_requested_countries() -> None:
    rows = _rows()
    # A row whose release is 2026-11-27 16:00 UTC is already 2026-11-28 KST.
    late = {
        **_row("Retail Inventories", "US"),
        "date": pd.Timestamp("2026-11-27 16:00", tz="UTC"),
    }
    # A country that was not requested must not be written under its market.
    other = {**_row("Interest Rate Decision", "KR"), "country": "DE", "id": "999"}
    fetch = _fake_fetch([*rows, late, other])

    report = await ec.collect_economic_calendar(
        date(2026, 11, 26),
        date(2026, 11, 27),
        ("KR", "US", "CN", "JP", "EU"),
        observed_at=OBSERVED,
        fetch_rows=fetch,
    )

    # Two fixture rows are released on 2026-11-28 KST (US 15:00Z and 21:30Z),
    # so they fall outside the 26..27 window; the late row added above is a
    # third. The fixture's own release days are 26 and 27 UTC, not KST.
    fixture_outside = 2
    assert report.fetch_error is None
    assert report.fetched == len(rows) + 2
    assert report.skipped["outside_window"] == fixture_outside + 1
    assert report.skipped["country_not_requested"] == 1
    assert report.in_window == len(report.records) == len(rows) - fixture_outside
    assert all(
        date(2026, 11, 26) <= record.partition_date <= date(2026, 11, 27)
        for record in report.records
    )
    # The seam receives the KST window; the one-day UTC shift the library needs
    # is applied inside the default fetch (tested separately below).
    assert fetch.calls == [
        (date(2026, 11, 26), date(2026, 11, 27), ("KR", "US", "CN", "JP", "EU"))
    ]


@pytest.mark.asyncio
async def test_partitions_are_planned_only_for_requested_markets() -> None:
    report = await ec.collect_economic_calendar(
        date(2026, 11, 26),
        date(2026, 11, 27),
        ("kr",),
        observed_at=OBSERVED,
        fetch_rows=_fake_fetch([]),
    )
    assert report.partitions == [
        ("kr", date(2026, 11, 26)),
        ("kr", date(2026, 11, 27)),
    ]
    assert report.to_dict()["countries"] == ["KR"]


@pytest.mark.asyncio
async def test_a_fetch_failure_is_reported_by_name_and_writes_nothing() -> None:
    async def broken(from_date, to_date, countries):
        raise ConnectionError("boom: endpoint URL with secret=abc")

    report = await ec.collect_economic_calendar(
        date(2026, 11, 26),
        date(2026, 11, 26),
        ("KR",),
        observed_at=OBSERVED,
        fetch_rows=broken,
    )
    assert report.fetch_error == "ConnectionError"
    assert report.records == []
    assert report.to_dict()["fetch_error"] == "ConnectionError"
    assert "secret" not in json.dumps(report.to_dict())


@pytest.mark.asyncio
async def test_the_default_fetch_calls_the_library_with_utc_days_and_no_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tvscreener

    calls: list[dict] = []

    def fake_library(start, end, countries=None, importance=None):
        calls.append(
            {
                "start": start,
                "end": end,
                "countries": countries,
                "importance": importance,
            }
        )
        return _library_frame()

    monkeypatch.setattr(tvscreener, "get_economic_calendar", fake_library)

    rows = await ec.fetch_economic_calendar_rows(
        date(2026, 11, 26), date(2026, 11, 27), ("KR", "US", "CN", "JP", "EU")
    )

    assert calls == [
        {
            "start": date(2026, 11, 25),
            "end": date(2026, 11, 27),
            "countries": ["KR", "US", "CN", "JP", "EU"],
            "importance": None,  # every importance level, tagged per row
        }
    ]
    assert len(rows) == 12


def test_window_validation_rejects_reversed_and_long_windows() -> None:
    with pytest.raises(ValueError):
        ec.validate_window(date(2026, 11, 27), date(2026, 11, 26))
    with pytest.raises(ValueError):
        ec.validate_window(date(2026, 1, 1), date(2026, 2, 15))
    ec.validate_window(date(2026, 11, 26), date(2026, 11, 26))


# -- retention, expectation, taxonomy ----------------------------------------


def test_the_new_source_is_a_known_taxonomy_source() -> None:
    assert "tradingview_calendar" in SOURCES


def test_the_new_source_is_a_partitioned_source_for_the_collection_read() -> None:
    from app.services.market_events import collection

    assert "tradingview_calendar" in collection.PARTITIONED_SOURCES


def test_no_retired_prune_triple_matches_a_row_this_collector_writes() -> None:
    """A prune run must not delete rows this collector writes (brief item 1)."""
    from scripts.prune_nonprice_history import MARKET_EVENT_RETIRED_TRIPLES

    written = {
        ("tradingview_calendar", ec.CATEGORY, market)
        for market in ("kr", "us", "global")
    }
    assert written.isdisjoint(set(MARKET_EVENT_RETIRED_TRIPLES))
    # The retired economic triples are the old feeds only.
    assert ("tradingview", "economic", "global") in MARKET_EVENT_RETIRED_TRIPLES


def test_the_collector_is_not_an_expected_source_until_it_is_registered() -> None:
    triples = {
        ("tradingview_calendar", ec.CATEGORY, market)
        for market in ("kr", "us", "global")
    }
    assert triples.isdisjoint(expected_sources.EXPECTED_SOURCES)
    for day in (date(2026, 11, 26), date(2026, 11, 28)):
        assert triples.isdisjoint(expected_sources.expected_sources_for_date(day))


# -- /invest calendar preference --------------------------------------------


def test_the_calendar_prefers_the_new_source_the_way_it_prefers_tradingview() -> None:
    from app.services.invest_view_model.calendar_service import (
        _dedupe_calendar_events,
        _source_priority,
    )

    assert _source_priority("tradingview_calendar") == _source_priority("tradingview")
    assert _source_priority("tradingview_calendar") > _source_priority("forexfactory")

    def event(source: str, title: str) -> SimpleNamespace:
        return SimpleNamespace(
            eventType="economic",
            market="global",
            title=title,
            source=source,
        )

    forexfactory = event("forexfactory", "Foreign Bond Investment")
    calendar = event("tradingview_calendar", "Foreign Bond Investment")
    for order in ([forexfactory, calendar], [calendar, forexfactory]):
        kept = _dedupe_calendar_events(list(order), date(2026, 11, 26))
        assert len(kept) == 1
        assert kept[0].source == "tradingview_calendar"


# -- boundary ----------------------------------------------------------------


def test_the_collector_imports_no_broker_order_or_watch_modules() -> None:
    sources = [
        Path(ec.__file__),
        Path(__file__).resolve().parents[3]
        / "scripts"
        / "collect_economic_calendar.py",
    ]
    forbidden = ("brokers", "order", "watch", "approval", "proposal", "mcp_server")
    for source in sources:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            elif isinstance(node, ast.Import):
                names.extend(alias.name for alias in node.names)
            for name in names:
                assert not any(part in name for part in forbidden), (source.name, name)
