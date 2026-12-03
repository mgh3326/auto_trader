from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import db
from app.services.candidate_scoring import early_detection, early_store
from app.services.candidate_scoring.early_quotes import prices_at
from app.services.candidate_scoring.early_rules import (
    KR_AUCTION_COLLECTION,
    LABEL_FINAL_AFTER,
    MINUTE,
    Minute,
    features,
    outcome,
)
from app.services.candidate_scoring.price_factors import Bar
from app.services.candidate_scoring.ranking import Candidate, Observation
from scripts import candidate_early_detection as cli

OPEN = datetime(2026, 11, 30, 0, tzinfo=UTC)


def minute(index: int, close: int = 100, value: int | None = 100) -> Minute:
    start = OPEN + index * MINUTE
    price = Decimal(close)
    return Minute(
        start,
        start + MINUTE,
        "fixture",
        price,
        price,
        price,
        Decimal(value) if value is not None else None,
    )


def test_features_exclude_late_receipts_and_require_complete_values():
    cutoff = OPEN + 3 * MINUTE + timedelta(seconds=1)
    partners = {"A": {"B": OPEN}}
    bars = {
        "A": [minute(0), minute(1, 101), minute(2, 102, 400)],
        "B": [
            minute(0),
            minute(1, 102),
            replace(minute(2, 103), first_received_at=cutoff),
        ],
    }
    observed, evidence = features("A", bars, partners, OPEN, cutoff, 2)
    assert observed["traded_value_acceleration"].value == 4
    assert "common_preferred_comovement" not in observed
    assert evidence["common_preferred_comovement"]["reason"] == "pair_bars_missing"
    bars["B"][2] = minute(2, 103)
    bars["A"][1] = minute(1, 101, None)
    observed, evidence = features("A", bars, partners, OPEN, cutoff, 2)
    assert observed["common_preferred_comovement"].value == 1
    assert "traded_value_acceleration" not in observed
    assert evidence["traded_value_acceleration"]["value"] is None


def test_pair_map_uses_observed_universe_without_seed():
    def row(symbol, name, common, exchange="KOSPI"):
        return {
            "symbol": symbol,
            "name": name,
            "is_common_share": common,
            "exchange": exchange,
            "updated_at": OPEN,
        }

    assert early_store.pair_map(
        [
            row("A", "기업", True),
            row("P", "기업2우B", False),
            row("X", "기업우", False, "KOSDAQ"),
            row("Y", "기업우C", True),
        ]
    ) == {"A": {"P": OPEN}, "P": {"A": OPEN}}
    assert early_store.pair_map([]) == {}


def test_outcome_waits_for_window_and_uses_only_received_bars():
    common = {
        "detected_at": OPEN,
        "opened": OPEN,
        "closed": OPEN + 60 * MINUTE,
        "price": Decimal(100),
        "previous_close": Decimal(100),
        "kr_auction": False,
    }
    bars = [minute(i, 110 if i == 20 else 100) for i in range(60)]
    maturity = OPEN + 30 * MINUTE
    assert (
        outcome("30", bars, label_at=maturity - timedelta(seconds=1), **common) is None
    )
    assert outcome("60", bars, label_at=maturity, **common) is None
    assert outcome("30", bars, label_at=maturity, **common) == {
        "max_return": "0.1",
        "min_return": "0",
        "reason": None,
        "max_return_bounds": ["0.1", "0.1"],
        "min_return_bounds": ["0", "0"],
        "closing_auction_included": False,
    }
    bars[20] = replace(bars[20], first_received_at=maturity + timedelta(seconds=1))
    assert outcome("30", bars, label_at=maturity, **common) is None
    bars.pop(20)
    finalizes = maturity + LABEL_FINAL_AFTER
    assert (
        outcome("30", bars, label_at=finalizes - timedelta(microseconds=1), **common)
        is None
    )
    assert (
        outcome("30", bars, label_at=finalizes, **common)["reason"]
        == "minute_coverage_missing"
    )


@pytest.mark.asyncio
async def test_label_rows_waits_for_late_minute_bar(monkeypatch):
    detected = OPEN + MINUTE + timedelta(seconds=10)
    ready = OPEN + 32 * MINUTE
    late = OPEN + 35 * MINUTE
    bars = [
        *[minute(i) for i in range(1, 31)],
        replace(minute(31, 110), first_received_at=late),
    ]
    monkeypatch.setattr(
        early_store, "session_bounds", Mock(return_value=(OPEN, OPEN + 390 * MINUTE))
    )
    monkeypatch.setattr(
        early_store, "load_minutes", AsyncMock(return_value={"A": bars})
    )
    monkeypatch.setattr(
        early_store,
        "report",
        AsyncMock(
            return_value=[
                {
                    "symbol": "A",
                    "rule": "scored_buy_v1",
                    "detected_at": detected.isoformat(),
                    "payload": {"return_price": "100", "previous_close": None},
                    "labels": {},
                }
            ]
        ),
    )
    db_session = AsyncMock()
    assert await early_detection.label_rows(db_session, "us", OPEN.date(), ready) == []
    rows = await early_detection.label_rows(db_session, "us", OPEN.date(), late)
    assert [row["kind"] for row in rows] == ["30"]
    assert rows[0]["payload"]["max_return_bounds"] == ["0", "0.1"]


def test_return_window_bounds_unproven_partial_extrema():
    detected = OPEN + timedelta(seconds=10)
    label = outcome(
        "30",
        [minute(i, 999 if i in (0, 30) else 100) for i in range(31)],
        detected_at=detected,
        opened=OPEN,
        closed=OPEN + 60 * MINUTE,
        label_at=OPEN + 31 * MINUTE,
        price=Decimal(100),
        previous_close=Decimal(100),
        kr_auction=False,
    )
    assert label["max_return"] is None
    assert label["max_return_bounds"] == ["0", "8.99"]
    assert label["min_return"] == "0"
    assert label["reason"] == "partial_boundary_extrema_unknown"


def test_first_plus_five_includes_auction_only_after_revision():
    close = OPEN + 3 * MINUTE
    bars = [
        minute(0),
        minute(1),
        minute(2),
        replace(
            minute(3, 105),
            revised_at=close + 5 * MINUTE,
        ),
    ]
    common = {
        "detected_at": OPEN + MINUTE,
        "opened": OPEN,
        "closed": close,
        "price": Decimal(100),
        "previous_close": Decimal(100),
        "kr_auction": True,
    }
    assert outcome("session", bars, label_at=close + 4 * MINUTE, **common) is None
    maturity = close + KR_AUCTION_COLLECTION
    late = [*bars[:-1], replace(bars[-1], revised_at=maturity + MINUTE)]
    assert outcome("session", late, label_at=maturity, **common) is None
    assert (
        outcome("session", late, label_at=maturity + MINUTE, **common)["close_return"]
        == "0.05"
    )
    result = outcome("session", bars, label_at=maturity, **common)
    assert result["first_plus_five_at"] == close.isoformat()
    assert result["lead_seconds"] == 120
    assert result["close_return"] == "0.05"
    assert (
        outcome("session", bars[1:], label_at=maturity + LABEL_FINAL_AFTER, **common)[
            "first_plus_five_reason"
        ]
        == "minute_coverage_missing"
    )


def test_lead_bounds_include_crossings_before_midminute_detection():
    detected = OPEN + timedelta(seconds=30)
    label = outcome(
        "session",
        [minute(0, 105), minute(1)],
        detected_at=detected,
        opened=OPEN,
        closed=OPEN + 2 * MINUTE,
        label_at=OPEN + 2 * MINUTE,
        price=None,
        previous_close=Decimal(100),
        kr_auction=False,
    )
    assert label["first_plus_five_at"] == (OPEN + MINUTE).isoformat()
    assert label["lead_seconds_bounds"] == [-30, 30]


def test_each_price_uses_its_own_stream_receipt():
    def entry(event, received, **fields):
        return f"{int(received.timestamp() * 1000)}-0", {
            "symbol": "005930",
            "session": "krx_regular",
            "ts": event.isoformat(),
            **fields,
        }

    cutoff = OPEN + MINUTE
    book_at = cutoff - timedelta(seconds=1)
    trade_at = cutoff - timedelta(seconds=2)
    prices = prices_at(
        [
            entry(book_at, cutoff + timedelta(seconds=1), price="999"),
            entry(book_at, book_at, bid1="100", bid_qty="1", ask1="101", ask_qty="1"),
            entry(trade_at, trade_at, price="100.5"),
            entry(OPEN, OPEN, price="99"),
        ],
        "kr",
        cutoff,
    )["005930"]
    assert prices["last_trade"]["value"] == "100.5"
    assert prices["last_trade"]["source_received_at"] == trade_at.isoformat()
    assert prices["ask"]["value"] == "101"
    assert prices["ask"]["source_received_at"] == book_at.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["detect", "label"])
async def test_cli_defaults_to_read_only(monkeypatch, action):
    args = cli.parse_args(
        [action, "--market", "kr"]
        + (["--day", "2026-11-30"] if action == "label" else [])
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    monkeypatch.setattr(db, "AsyncSessionLocal", Mock(return_value=session))
    monkeypatch.setattr(
        cli,
        f"{'detection' if action == 'detect' else 'label'}_rows",
        AsyncMock(return_value=[{"symbol": "A"}]),
    )
    result = await cli.run(args)
    assert result["dry_run"] is True
    assert result["inserted"] == 0
    assert result["rows"] == [{"symbol": "A"}]
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_detection_uses_scored_rows_and_preserves_unknown_price(monkeypatch):
    cutoff = OPEN + 5 * MINUTE
    known = OPEN - MINUTE
    monkeypatch.setattr(
        early_store, "session_bounds", Mock(return_value=(OPEN, OPEN + 60 * MINUTE))
    )
    monkeypatch.setattr(early_store, "load_pairs", AsyncMock(return_value={}))
    monkeypatch.setattr(early_store, "load_minutes", AsyncMock(return_value={}))
    monkeypatch.setattr(
        early_detection, "load_prices", AsyncMock(return_value=({}, "fixture_unknown"))
    )
    required = ("rsi", "momentum", "turnover", "volatility", "distance_to_support")

    def complete(value: int, seen: datetime, source: str) -> dict[str, Observation]:
        # hk 7548: rows missing a required buy factor are outside the ranking.
        # Only momentum differs, so the ranking still follows momentum.
        return {
            name: Observation(
                Decimal(value if name == "momentum" else 1), known, seen, source
            )
            for name in required
        }

    candidates = [
        Candidate("A", complete(2, known, "test")),
        Candidate("B", complete(1, known, "test")),
        Candidate("C", complete(3, cutoff, "late")),
    ]
    monkeypatch.setattr(
        early_detection,
        "load_candidates",
        AsyncMock(return_value=({"buy": candidates, "sell": []}, {}, {})),
    )
    previous = OPEN - timedelta(days=3) + timedelta(hours=11)
    monkeypatch.setattr(
        early_detection,
        "daily_bars",
        AsyncMock(
            return_value={
                "A": [Bar(Decimal(100), Decimal(99), None, previous, known, "fixture")],
            }
        ),
    )
    rows = await early_detection.detection_rows(
        AsyncMock(), "kr", cutoff, cli.load_policy(), 5
    )
    assert [row["symbol"] for row in rows] == ["A", "B"]
    assert rows[0]["rule"] == "scored_buy_v1"
    evidence = rows[0]["payload"]
    # Five required factors; only momentum separates A and B (hk 7548 policy v3).
    assert evidence["score"] == "3/5"
    assert (
        evidence["candidate"]["factors"]["momentum"]["observation"]["source"] == "test"
    )
    assert evidence["prices"]["ask"] == {"value": None, "reason": "fixture_unknown"}
    assert evidence["previous_close"]["value"] == "100"
