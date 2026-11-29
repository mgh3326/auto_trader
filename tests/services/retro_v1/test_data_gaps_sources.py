"""ROB-3873 data_gaps sources: crypto indicators, candles, market events, research
reports, valuation snapshots. Fake sessions only; no DB, network or broker."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as ns

import pytest

from app.mcp_server.tooling.fundamentals import _crypto_regime
from app.services.retro_v1 import read_data_gaps
from app.services.retro_v1.data_gaps import (
    CRYPTO_OI_DISABLED,
    CRYPTO_REGIME_STALE_AFTER_SECONDS,
    crypto_insight_state,
)
from app.services.retro_v1.envelope import KST
from tests.services.retro_v1.support import WithParams, operational_error, validate
from tests.services.retro_v1.test_other_readers import (
    _flat,
    crypto_snapshot,
    gap_session,
)

pytestmark = pytest.mark.unit

NOW = datetime.now(UTC)
REGIME_SOURCE = Path(_crypto_regime.__file__).read_text(encoding="utf-8")


def crypto_route(rows):
    def route(sql: str, params: dict):
        wanted = _flat(params)
        return [r for r in rows if r.metric in wanted and r.provider in wanted]

    return WithParams(route)


def by_dataset(response):
    return {row["dataset"]: row for row in response["data"]}


def _benzinga_run_rows(*, status: str, reason: str | None, row_count: int):
    run_id = uuid.uuid4()
    captured_at = datetime.now(UTC)
    return [
        ns(
            run_id=run_id,
            snapshot_at=captured_at,
            trading_date=captured_at.date(),
            surface=f"us:benzinga_pro:us_regular:{side}",
            status=status,
            reason=reason,
            row_count=row_count,
        )
        for side in ("up", "down")
    ]


async def _benzinga_gap_response(run_rows):
    return await read_data_gaps(
        gap_session(
            **{
                "FROM market_events": [],
                "FROM market_event_ingestion_partitions": [],
                "FROM invest_momentum_event_runs": run_rows,
            }
        )
    )


@pytest.mark.asyncio
async def test_recent_empty_benzinga_capture_is_not_a_data_gap() -> None:
    response = await _benzinga_gap_response(
        _benzinga_run_rows(status="empty", reason="no_rows", row_count=0)
    )
    validate(response, "DataGapsResponse")
    assert "market_events.benzinga_pro.breaking_news.us" not in by_dataset(response)


@pytest.mark.asyncio
async def test_missing_benzinga_capture_is_reported_as_stale_lag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.market_events import freshness_service

    monkeypatch.setattr(freshness_service.settings, "BENZINGA_PRO_INGEST_ENABLED", True)
    response = await _benzinga_gap_response([])
    validate(response, "DataGapsResponse")
    row = by_dataset(response)["market_events.benzinga_pro.breaking_news.us"]
    assert row["missing_reason"] == "stale"


@pytest.mark.asyncio
async def test_benzinga_capture_error_is_incomplete_evidence() -> None:
    response = await _benzinga_gap_response(
        _benzinga_run_rows(status="error", reason="timeout", row_count=0)
    )
    validate(response, "DataGapsResponse")
    row = by_dataset(response)["market_events.benzinga_pro.breaking_news.us"]
    assert row["missing_reason"] == "incomplete_evidence"


# --------------------------------------------------------------------------
# crypto indicators
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_fear_greed_70_days_old_is_a_stale_row_and_fresh_tvl_is_not() -> None:
    old_fear = crypto_snapshot(
        "fear_greed",
        "alternative_me",
        snapshot_at=NOW - timedelta(days=70),
    )
    fresh_tvl = crypto_snapshot(
        "tvl", "defillama", symbol="bitcoin", snapshot_at=NOW - timedelta(hours=1)
    )
    session = gap_session(
        crypto_insight_snapshots=crypto_route([old_fear, fresh_tvl]),
    )
    response = await read_data_gaps(session)
    validate(response, "DataGapsResponse")
    rows = by_dataset(response)

    fear = rows["crypto_insight.fear_greed"]
    assert fear["missing_reason"] == "stale"
    assert fear["last_updated_at"] is not None
    assert fear["source"] == "alternative_me"
    assert "crypto_insight.defi_tvl" not in rows


@pytest.mark.asyncio
async def test_disabled_open_interest_is_an_unsupported_row() -> None:
    response = await read_data_gaps(gap_session())
    validate(response, "DataGapsResponse")
    oi = by_dataset(response)["crypto_insight.aggregate_oi"]
    assert oi["missing_reason"] == "unsupported"
    assert oi["last_updated_at"] is None
    assert oi["source"] == "coinglass"
    assert oi["basis"] == "inference"


@pytest.mark.asyncio
async def test_a_snapshot_inside_its_own_freshness_window_is_not_a_gap() -> None:
    # 2 h old: stale against its own 1 h window, fresh against the 24 h default.
    tight = crypto_snapshot(
        "fear_greed",
        "alternative_me",
        snapshot_at=NOW - timedelta(hours=2),
        freshness_seconds=3600,
    )
    loose = crypto_snapshot(
        "stablecoin_supply",
        "defillama",
        snapshot_at=NOW - timedelta(hours=2),
    )
    session = gap_session(
        crypto_insight_snapshots=crypto_route([tight, loose]),
    )
    rows = by_dataset(await read_data_gaps(session))
    assert rows["crypto_insight.fear_greed"]["missing_reason"] == "stale"
    assert "crypto_insight.stablecoin_supply" not in rows


@pytest.mark.asyncio
async def test_a_missing_crypto_indicator_is_missing_data_not_fresh() -> None:
    session = gap_session(crypto_insight_snapshots=crypto_route([]))
    response = await read_data_gaps(session)
    validate(response, "DataGapsResponse")
    row = by_dataset(response)["crypto_insight.breadth"]
    assert row["missing_reason"] == "missing_data"
    assert row["last_updated_at"] is None


@pytest.mark.asyncio
async def test_reference_only_breadth_snapshot_is_unsupported() -> None:
    breadth = crypto_snapshot(
        "tv_crypto_breadth",
        "tradingview",
        value=None,
        snapshot_at=NOW,
    )
    response = await read_data_gaps(
        gap_session(crypto_insight_snapshots=crypto_route([breadth]))
    )
    row = by_dataset(response)["crypto_insight.breadth"]
    assert row["missing_reason"] == "unsupported"
    assert row["last_updated_at"] is None
    assert row["source"] == "tradingview"
    assert row["basis"] == "inference"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age", "expected_reason"),
    [(timedelta(hours=1), None), (timedelta(days=2), "stale")],
)
async def test_valued_breadth_snapshot_keeps_freshness_rule(
    age, expected_reason
) -> None:
    breadth = crypto_snapshot(
        "tv_crypto_breadth",
        "tradingview",
        value=0.42,
        snapshot_at=NOW - age,
    )
    response = await read_data_gaps(
        gap_session(crypto_insight_snapshots=crypto_route([breadth]))
    )
    row = by_dataset(response).get("crypto_insight.breadth")
    if expected_reason is None:
        assert row is None
    else:
        assert row["missing_reason"] == expected_reason


# --------------------------------------------------------------------------
# candles: stale against the last confirmed session / crypto's last closed day
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_minute_and_daily_bars_older_than_the_last_session_are_stale() -> None:
    ten_days_ago = NOW - timedelta(days=10)
    session = gap_session(
        **{
            "FROM research.kr_candles_1m": [ns(latest=ten_days_ago)],
            "FROM public.crypto_candles_1d": [ns(latest=ten_days_ago)],
        }
    )
    response = await read_data_gaps(session)
    validate(response, "DataGapsResponse")
    rows = by_dataset(response)
    assert rows["candles_1m.kr"]["missing_reason"] == "stale"
    assert rows["candles_1m.kr"]["last_updated_at"] is not None
    assert rows["candles_1d.crypto"]["missing_reason"] == "stale"
    assert "candles_1m.us" not in rows  # still fresh in this fixture


@pytest.mark.asyncio
async def test_bars_with_no_rows_at_all_are_missing_data() -> None:
    session = gap_session(**{"FROM research.us_candles_1m": [ns(latest=None)]})
    rows = by_dataset(await read_data_gaps(session))
    assert rows["candles_1m.us"]["missing_reason"] == "missing_data"


# --------------------------------------------------------------------------
# market events: a failure text never reaches the response
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_failed_market_event_partition_is_a_row_and_its_error_never_leaks() -> (
    None
):
    secret = "SECRET-PROVIDER-ERROR-TEXT-4242 https://provider.example/key=abc"
    now = NOW
    today = now.astimezone(KST).date()
    yesterday = today - timedelta(days=1)
    dart = [
        ns(
            source="dart",
            category="disclosure",
            market="kr",
            partition_date=yesterday,
            status="succeeded",
            finished_at=now,
            last_error=None,
            event_count=3,
        ),
        ns(
            source="dart",
            category="disclosure",
            market="kr",
            partition_date=today,
            status="failed",
            finished_at=now,
            last_error=secret,
            event_count=0,
        ),
    ]
    others = [
        ns(
            source=s,
            category=c,
            market=m,
            partition_date=today,
            status="succeeded",
            finished_at=now,
            last_error=None,
            event_count=1,
        )
        for s, c, m in (
            ("finnhub", "earnings", "us"),
            ("forexfactory", "economic", "global"),
            ("wisefn", "earnings", "kr"),
        )
    ]
    session = gap_session(**{"FROM market_event_ingestion_partitions": dart + others})
    response = await read_data_gaps(session)
    validate(response, "DataGapsResponse")
    row = by_dataset(response)["market_events.dart.disclosure.kr"]
    assert row["missing_reason"] == "incomplete_evidence"
    assert secret not in json.dumps(response)
    assert "provider.example" not in json.dumps(response)


@pytest.mark.asyncio
async def test_news_reaction_partitions_never_change_the_market_event_gaps() -> None:
    # hk 7194: a high-volume opt-in category is not calendar coverage. A failed
    # news_reaction partition must not add a gap, and a fresh one must not clear
    # one either.
    now = NOW
    today = now.astimezone(KST).date()
    reaction = [
        ns(
            source="benzinga",
            category="news_reaction",
            market="us",
            partition_date=today,
            status=status,
            finished_at=now,
            last_error=None,
            event_count=count,
        )
        for status, count in (("failed", 0), ("succeeded", 7))
    ]

    async def market_event_rows(partitions):
        session = gap_session(**{"FROM market_event_ingestion_partitions": partitions})
        response = await read_data_gaps(session)
        validate(response, "DataGapsResponse")
        return {
            row["dataset"]: row
            for row in response["data"]
            if row["dataset"].startswith("market_events.")
        }

    without = await market_event_rows([])
    with_reaction = await market_event_rows(reaction[:1])
    with_fresh = await market_event_rows(reaction[1:])

    assert with_reaction == without
    assert with_fresh == without
    assert not any("news_reaction" in dataset for dataset in with_reaction)


@pytest.mark.asyncio
async def test_an_expected_market_event_source_with_no_partitions_is_missing() -> None:
    session = gap_session(**{"FROM market_event_ingestion_partitions": []})
    response = await read_data_gaps(session)
    rows = by_dataset(response)
    assert rows["market_events.finnhub.earnings.us"]["missing_reason"] == "missing_data"
    assert rows["market_events.dart.disclosure.kr"]["missing_reason"] == "missing_data"


@pytest.mark.asyncio
async def test_manual_only_market_event_sources_are_never_reported_missing() -> None:
    # forexfactory (economic/global) and wisefn (earnings/kr) have no scheduled
    # ingestion, so an empty partition table must not report them as missing
    # from the EXPECTED_SOURCES loop.
    # Finding: MarketEventsFreshnessService.compute() takes its keys from
    # partitions AND from MarketEvent rows in the window ("FROM market_events",
    # _fetch_event_counts). A key with events but no succeeded partition gets
    # latest_succeeded_partition_date=None and data_gaps reports it as
    # missing_data, whatever EXPECTED_SOURCES says. That is by design and is
    # not changed here. Real data reaches it only with event rows in the window
    # and no succeeded partition, e.g. after a failed manual run. The fixture's
    # shared "FROM market_events" route supplies event rows for every source
    # without partitions, so it is cleared to isolate the expected-set behavior.
    session = gap_session(
        **{"FROM market_event_ingestion_partitions": [], "FROM market_events": []}
    )
    response = await read_data_gaps(session)
    missing = {
        row["dataset"]
        for row in response["data"]
        if row["dataset"].startswith("market_events.")
        and row.get("missing_reason") == "missing_data"
    }
    assert missing == {
        "market_events.finnhub.earnings.us",
        "market_events.dart.disclosure.kr",
    }


# --------------------------------------------------------------------------
# one source failing is its own unknown; the others still report
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_one_db_failure_is_an_unknown_and_other_rows_remain() -> None:
    session = gap_session(**{"FROM research.kr_candles_1m": operational_error()})
    response = await read_data_gaps(session)
    validate(response, "DataGapsResponse")
    assert response["total"] is None
    fields = {(u["field"], u["reason"]) for u in response["unknowns"]}
    assert ("source.candles_1m.kr", "upstream_error") in fields
    assert ("total", "count_unavailable") in fields
    datasets = {row["dataset"] for row in response["data"]}
    assert "candles_1m.kr" not in datasets
    assert "crypto_insight.aggregate_oi" in datasets
    assert "negative_class_recording.kr" in datasets


@pytest.mark.asyncio
async def test_a_non_db_exception_from_one_source_is_contained_and_not_echoed() -> None:
    boom = RuntimeError("secret-boom-detail https://internal.example/x")
    session = gap_session(**{"FROM research_report_ingestion_runs": boom})
    response = await read_data_gaps(session)
    validate(response, "DataGapsResponse")
    assert response["total"] is None
    assert ("source.research_reports", "upstream_error") in {
        (u["field"], u["reason"]) for u in response["unknowns"]
    }
    serialized = json.dumps(response)
    assert "secret-boom-detail" not in serialized
    assert "internal.example" not in serialized
    assert "research_reports" not in {row["dataset"] for row in response["data"]}
    assert "crypto_insight.aggregate_oi" in {row["dataset"] for row in response["data"]}


# --------------------------------------------------------------------------
# pin tests: the copied rules must match the regime view they came from
# --------------------------------------------------------------------------
def test_the_copied_crypto_threshold_is_the_regime_views_threshold() -> None:
    assert (
        CRYPTO_REGIME_STALE_AFTER_SECONDS == _crypto_regime._REGIME_STALE_AFTER_SECONDS
    )


@pytest.mark.parametrize("freshness_seconds", [None, 0, 1, 3600, 86400, 172800])
@pytest.mark.parametrize(
    "age_seconds", [0, 1, 3599, 3600, 3601, 86399, 86400, 86401, 10**6]
)
def test_the_copied_rule_agrees_with_the_regime_view_at_every_boundary(
    freshness_seconds, age_seconds
) -> None:
    now = datetime(2026, 11, 11, tzinfo=UTC)
    snapshot = ns(
        snapshot_at=now - timedelta(seconds=age_seconds),
        freshness_seconds=freshness_seconds,
    )
    expected = _crypto_regime._state_for(snapshot, now=now)
    assert (
        crypto_insight_state(snapshot.snapshot_at, freshness_seconds, now) == expected
    )


def test_the_disabled_open_interest_fact_is_the_regime_views_fact() -> None:
    assert CRYPTO_OI_DISABLED is True
    assert re.search(r'"aggregate_oi":\s*\{\s*"state":\s*"disabled"', REGIME_SOURCE), (
        "the regime view no longer reports aggregate_oi as disabled"
    )


# --------------------------------------------------------------------------
# trading-day rule: exchange-local dates and completion (review r1)
# --------------------------------------------------------------------------
from datetime import date  # noqa: E402

from app.services.retro_v1 import data_gaps as dg  # noqa: E402


def test_a_korean_tuesday_morning_expects_the_new_york_monday_close() -> None:
    # Tue 2026-11-10 08:00 KST = Mon 2026-11-09 18:00 ET, after the 16:00 ET close.
    as_of = datetime(2026, 11, 9, 23, 0, tzinfo=UTC)
    assert dg.expected_bar_day("us", as_of, completed=True) == date(2026, 11, 9)


def test_daily_bars_expect_the_last_closed_session_and_minute_bars_the_open_one() -> (
    None
):
    # Wed 2026-11-11 09:00 KST. KR's Wednesday session has opened but not closed;
    # NY is still on Tuesday, whose session has closed.
    as_of = datetime(2026, 11, 11, 0, 0, tzinfo=UTC)
    assert dg.expected_bar_day("kr", as_of, completed=True) == date(2026, 11, 10)
    assert dg.expected_bar_day("us", as_of, completed=True) == date(2026, 11, 10)
    assert dg.expected_bar_day("kr", as_of, completed=False) == date(2026, 11, 11)
    assert dg.expected_bar_day("us", as_of, completed=False) == date(2026, 11, 10)


def test_crypto_expects_the_last_closed_utc_day() -> None:
    as_of = datetime(2026, 11, 11, 0, 30, tzinfo=UTC)
    assert dg.expected_bar_day("crypto", as_of, completed=True) == date(2026, 11, 10)


def test_a_calendar_that_cannot_classify_the_day_raises_instead_of_guessing(
    monkeypatch,
) -> None:
    monkeypatch.setattr(dg, "trading_session_status", lambda market, day: "unknown")
    with pytest.raises(LookupError):
        dg.expected_bar_day("us", datetime(2026, 11, 11, tzinfo=UTC), completed=True)


def test_daily_bars_are_compared_on_their_utc_session_date() -> None:
    # Daily bars are stored at UTC midnight of their session date. In New York
    # that instant is still the previous evening, so only the UTC date is right.
    bar = datetime(2026, 11, 9, 0, 0, tzinfo=UTC)
    row, _ = dg._bar_gap(
        dataset="candles_1d.us",
        latest_time=bar,
        trading_day=date(2026, 11, 9),
        day_zone=UTC,
    )
    assert row is None
