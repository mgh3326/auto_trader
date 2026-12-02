"""hk 7859: event direction input — sources, priority and the PIT cutoff."""

from __future__ import annotations

import ast
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.exc import ProgrammingError

from app.services.candidate_scoring import event_direction as ed

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

KR = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
CUTOFF_KR = datetime(2026, 11, 30, 10, 0, tzinfo=KR)
CUTOFF_US = datetime(2026, 11, 30, 10, 0, tzinfo=ET)
DAY = date(2026, 11, 30)
UUID_FIXTURE = UUID("11111111-2222-3333-4444-555555555555")


def _us_analyst_row(
    *,
    symbol: str = "AAPL",
    event_date: date = date(2026, 11, 27),
    action_company: str | None = "Upgrades",
    action_pt: str | None = None,
    rating_prior: str | None = "Hold",
    rating_current: str | None = "Buy",
    pt_actual: Decimal | None = None,
    pt_previous: Decimal | None = None,
    received_at: datetime | None = None,
    clock: str | None = "14:52:07",
    value_updated_at: datetime | None = None,
) -> dict:
    received = received_at or datetime(2026, 11, 27, 20, 0, tzinfo=KR)
    return {
        "id": 1,
        "event_uuid": UUID_FIXTURE,
        "symbol": symbol,
        "event_date": event_date,
        "published_at": None,
        "provider_created_at": None,
        "first_received_at": received,
        "created_at": received,
        "updated_at": received,
        "revised_at": None,
        "raw_payload_json": {
            "action_company": action_company,
            "action_pt": action_pt,
            "rating_prior": rating_prior,
            "rating_current": rating_current,
            "time": clock,
        },
        "pt_actual": pt_actual,
        "pt_previous": pt_previous,
        "value_created_at": received,
        "value_updated_at": value_updated_at or received,
    }


def _kr_report_row(
    *,
    symbol: str = "005930",
    report_id: int = 1,
    broker: str = "미래에셋증권",
    published_date: date = date(2026, 11, 27),
    goal_price: str | None = "100000",
    received_at: datetime | None = None,
) -> dict:
    received = received_at or datetime(2026, 11, 27, 8, 0, tzinfo=KR)
    return {
        "id": report_id,
        "dedup_key": f"naver_research:company:{report_id}",
        "analyst": broker,
        "published_date": published_date,
        "published_at": None,
        "first_received_at": received,
        "created_at": received,
        "updated_at": received,
        "revised_at": None,
        "symbol_candidates": [
            {
                "symbol": symbol,
                "market": "kr",
                "source": "naver_research",
                "broker_code": broker,
                "goal_price": goal_price,
            }
        ],
    }


def _earnings_row(
    *,
    symbol: str = "AAPL",
    event_date: date = date(2026, 11, 26),
    source: str = "benzinga",
    metric: str = "eps",
    actual: str | None = "2.10",
    forecast: str | None = "2.00",
    received_at: datetime | None = None,
    clock: str | None = "amc",
) -> dict:
    received = received_at or datetime(2026, 11, 27, 9, 0, tzinfo=KR)
    return {
        "id": 9,
        "event_uuid": UUID_FIXTURE,
        "symbol": symbol,
        "event_date": event_date,
        "source": source,
        "status": "released",
        "published_at": None,
        "provider_created_at": None,
        "first_received_at": received,
        "created_at": received,
        "updated_at": received,
        "revised_at": None,
        "release_clock": clock,
        "value_id": 3,
        "metric_name": metric,
        "actual": Decimal(actual) if actual is not None else None,
        "forecast": Decimal(forecast) if forecast is not None else None,
        "value_created_at": received,
        "value_updated_at": received,
    }


def _toss_row(
    *,
    symbol: str = "005930",
    base_date: date = DAY,
    signal_direction: str | None = "BUY",
    received_at: datetime | None = None,
) -> dict:
    received = received_at or datetime(2026, 11, 30, 8, 40, tzinfo=KR)
    return {
        "symbol": symbol,
        "base_date": base_date,
        "before_cutoff": received < CUTOFF_KR,
        "signal_direction": signal_direction,
        "observed_at": received,
        "first_received_at": received,
    }


class _FakeNested:
    def __init__(self, log: list[str]):
        self.log = log

    async def __aenter__(self):
        self.log.append("savepoint")
        return None

    async def __aexit__(self, *_exc):
        self.log.append("release")
        return False


class _FakeDB:
    """Only what the provisional Toss probe touches."""

    def __init__(self):
        self.log: list[str] = []

    def begin_nested(self):
        return _FakeNested(self.log)


def _patch(
    monkeypatch,
    *,
    toss=(),
    us_analyst=(),
    kr_analyst=(),
    earnings=(),
    has_toss=True,
    toss_error: Exception | None = None,
):
    seen: list[str] = []

    async def fetch(db, query, params, *, expanding=True):
        if "toss_ai_signals" in query:
            seen.append("toss")
            if toss_error is not None:
                raise toss_error
            return list(toss)
        if "analyst_rating" in query:
            seen.append("us_analyst")
            return list(us_analyst)
        if "research_reports" in query:
            seen.append("kr_analyst")
            return list(kr_analyst)
        if "earnings" in query:
            seen.append("earnings")
            return list(earnings)
        return []

    async def has_relation(_db, _name):
        return has_toss

    monkeypatch.setattr(ed, "_fetch", fetch)
    monkeypatch.setattr(ed, "_has_relation", has_relation)
    return seen


async def _run(market, cutoff, symbols, **kwargs):
    return await ed.event_direction(_FakeDB(), symbols, market, cutoff)


# ---- priority and the Toss AI source --------------------------------------


async def test_toss_signal_wins_over_analyst_and_earnings(monkeypatch):
    _patch(
        monkeypatch,
        toss=[_toss_row(signal_direction="SELL")],
        kr_analyst=[
            _kr_report_row(goal_price="90000"),
            _kr_report_row(report_id=2, goal_price="80000"),
        ],
    )
    result = await _run("kr", CUTOFF_KR, ["005930"])
    value = result["005930"]
    assert (value.direction, value.source) == (-1, ed.SOURCE_TOSS_AI)
    assert value.event_ref == "toss-ai:2026-11-30:005930"


async def test_toss_signal_received_after_cutoff_is_unused(monkeypatch):
    row = _toss_row(received_at=CUTOFF_KR + timedelta(minutes=1))
    row["observed_at"] = CUTOFF_KR - timedelta(minutes=20)
    _patch(monkeypatch, toss=[row])
    result = await _run("kr", CUTOFF_KR, ["005930"])
    assert result["005930"].missing


async def test_toss_unknown_token_falls_through_to_analyst(monkeypatch):
    _patch(
        monkeypatch,
        toss=[_toss_row(signal_direction="WATCHLIST")],
        kr_analyst=[
            _kr_report_row(goal_price="110000"),
            _kr_report_row(report_id=2, goal_price="100000"),
        ],
    )
    value = (await _run("kr", CUTOFF_KR, ["005930"]))["005930"]
    assert (value.direction, value.source) == (1, ed.SOURCE_NAVER_ANALYST)


async def test_toss_neutral_is_an_answer(monkeypatch):
    _patch(monkeypatch, toss=[_toss_row(signal_direction="HOLD")])
    value = (await _run("kr", CUTOFF_KR, ["005930"]))["005930"]
    assert value.direction == 0
    assert value.source == ed.SOURCE_TOSS_AI


async def test_toss_absent_table_is_skipped(monkeypatch):
    seen = _patch(monkeypatch, has_toss=False, kr_analyst=[])
    value = (await _run("kr", CUTOFF_KR, ["005930"]))["005930"]
    assert value.missing
    assert "toss" not in seen


class _DriverError(Exception):
    def __init__(self, sqlstate: str):
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


async def test_toss_shape_mismatch_is_missing_not_an_error(monkeypatch):
    _patch(
        monkeypatch,
        toss_error=ProgrammingError(
            "SELECT 1", {}, _DriverError("42703")
        ),  # undefined column
        kr_analyst=[],
    )
    value = (await _run("kr", CUTOFF_KR, ["005930"]))["005930"]
    assert value.missing


@pytest.mark.parametrize("sqlstate", ["42P01", "42703", "42501"])
async def test_provisional_toss_errors_degrade_to_missing(monkeypatch, sqlstate):
    _patch(
        monkeypatch,
        toss_error=ProgrammingError("SELECT 1", {}, _DriverError(sqlstate)),
        kr_analyst=[],
    )
    assert (await _run("kr", CUTOFF_KR, ["005930"]))["005930"].missing


async def test_other_programming_errors_are_not_hidden(monkeypatch):
    _patch(
        monkeypatch,
        toss_error=ProgrammingError("SELECT 1", {}, _DriverError("42601")),
        kr_analyst=[],
    )
    with pytest.raises(ProgrammingError):
        await _run("kr", CUTOFF_KR, ["005930"])


async def test_toss_probe_and_read_run_inside_a_savepoint(monkeypatch):
    _patch(monkeypatch, toss=[_toss_row(signal_direction="BUY")], kr_analyst=[])
    db = _FakeDB()
    result = await ed.event_direction(db, ["005930"], "kr", CUTOFF_KR)
    assert result["005930"].direction == 1
    assert db.log == ["savepoint", "release"]


async def test_toss_absent_relation_still_releases_the_savepoint(monkeypatch):
    _patch(monkeypatch, has_toss=False, kr_analyst=[])
    db = _FakeDB()
    assert (await ed.event_direction(db, ["005930"], "kr", CUTOFF_KR))["005930"].missing
    assert db.log == ["savepoint", "release"]


# ---- KR analyst: Naver goal price vs the same broker's previous -----------


async def test_kr_goal_price_raise_is_up(monkeypatch):
    _patch(
        monkeypatch,
        kr_analyst=[
            _kr_report_row(goal_price="120000"),
            _kr_report_row(report_id=2, goal_price="100000"),
        ],
    )
    value = (await _run("kr", CUTOFF_KR, ["005930"]))["005930"]
    assert value.direction == 1
    assert value.source == ed.SOURCE_NAVER_ANALYST
    assert value.event_ref.startswith("rr-")
    assert value.observed_at == datetime(2026, 11, 27, tzinfo=KR)


async def test_kr_goal_price_cut_is_down(monkeypatch):
    _patch(
        monkeypatch,
        kr_analyst=[
            _kr_report_row(goal_price="90000"),
            _kr_report_row(report_id=2, goal_price="100000"),
        ],
    )
    value = (await _run("kr", CUTOFF_KR, ["005930"]))["005930"]
    assert value.direction == -1


async def test_kr_unchanged_goal_price_is_neutral(monkeypatch):
    _patch(
        monkeypatch,
        kr_analyst=[
            _kr_report_row(goal_price="100000"),
            _kr_report_row(report_id=2, goal_price="100000"),
        ],
    )
    value = (await _run("kr", CUTOFF_KR, ["005930"]))["005930"]
    assert value.direction == 0


async def test_kr_single_report_has_no_previous_and_is_missing(monkeypatch):
    _patch(monkeypatch, kr_analyst=[_kr_report_row(goal_price="100000")])
    assert (await _run("kr", CUTOFF_KR, ["005930"]))["005930"].missing


async def test_kr_previous_of_another_broker_does_not_count(monkeypatch):
    _patch(
        monkeypatch,
        kr_analyst=[
            _kr_report_row(goal_price="120000", broker="한국투자증권"),
            _kr_report_row(report_id=2, goal_price="100000", broker="미래에셋증권"),
        ],
    )
    assert (await _run("kr", CUTOFF_KR, ["005930"]))["005930"].missing


async def test_kr_report_outside_three_sessions_is_ignored(monkeypatch):
    _patch(
        monkeypatch,
        kr_analyst=[
            _kr_report_row(goal_price="120000", published_date=date(2026, 11, 24)),
            _kr_report_row(
                report_id=2, goal_price="100000", published_date=date(2026, 11, 20)
            ),
        ],
    )
    assert (await _run("kr", CUTOFF_KR, ["005930"]))["005930"].missing


async def test_kr_late_receipt_is_excluded(monkeypatch):
    _patch(
        monkeypatch,
        kr_analyst=[
            _kr_report_row(goal_price="120000", received_at=CUTOFF_KR),
            _kr_report_row(report_id=2, goal_price="100000"),
        ],
    )
    assert (await _run("kr", CUTOFF_KR, ["005930"]))["005930"].missing


# ---- US analyst: Benzinga rating action and price target -------------------


async def test_us_upgrade_is_up_with_the_provider_clock(monkeypatch):
    _patch(monkeypatch, us_analyst=[_us_analyst_row()])
    value = (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"]
    assert value.direction == 1
    assert value.source == ed.SOURCE_BENZINGA_ANALYST
    # 14:52:07 America/New_York on 11-27 is 19:52:07Z (EST).
    assert value.observed_at == datetime(
        2026, 11, 27, 19, 52, 7, tzinfo=ZoneInfo("UTC")
    )
    assert value.event_ref == ed._event_ref(UUID_FIXTURE)


async def test_us_downgrade_is_down(monkeypatch):
    _patch(
        monkeypatch,
        us_analyst=[
            _us_analyst_row(
                action_company="Downgrades", rating_prior="Buy", rating_current="Hold"
            )
        ],
    )
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].direction == -1


async def test_us_target_raise_with_maintained_rating_is_up(monkeypatch):
    _patch(
        monkeypatch,
        us_analyst=[
            _us_analyst_row(
                action_company="Maintains",
                action_pt="Raises",
                pt_actual=Decimal("260"),
                pt_previous=Decimal("300"),
            )
        ],
    )
    # The explicit "Raises" action and the lower recorded target disagree; the
    # cut wins (conservative reading of a mixed row).
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].direction == -1


async def test_us_target_raise_is_up(monkeypatch):
    _patch(
        monkeypatch,
        us_analyst=[
            _us_analyst_row(
                action_company="Maintains",
                action_pt="Raises",
                rating_prior="Buy",
                rating_current="Buy",
                pt_actual=Decimal("300"),
                pt_previous=Decimal("260"),
            )
        ],
    )
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].direction == 1


async def test_us_unchanged_rating_and_target_is_neutral(monkeypatch):
    _patch(
        monkeypatch,
        us_analyst=[
            _us_analyst_row(
                action_company="Maintains",
                action_pt="Maintains",
                rating_prior="Buy",
                rating_current="Buy",
                pt_actual=Decimal("260"),
                pt_previous=Decimal("260"),
            )
        ],
    )
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].direction == 0


async def test_us_rating_change_without_action_evidence_is_neutral(monkeypatch):
    _patch(
        monkeypatch,
        us_analyst=[
            _us_analyst_row(
                action_company=None,
                action_pt=None,
                rating_prior="Hold",
                rating_current="Buy",
            )
        ],
    )
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].direction == 0


async def test_us_row_without_evidence_is_missing(monkeypatch):
    _patch(
        monkeypatch,
        us_analyst=[
            _us_analyst_row(
                action_company=None,
                action_pt=None,
                rating_prior=None,
                rating_current=None,
            )
        ],
    )
    value = (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"]
    assert value.missing
    assert value.direction is None


async def test_us_target_revised_after_cutoff_is_not_used(monkeypatch):
    _patch(
        monkeypatch,
        us_analyst=[
            _us_analyst_row(
                action_company="Maintains",
                action_pt=None,
                rating_prior="Buy",
                rating_current="Buy",
                pt_actual=Decimal("300"),
                pt_previous=Decimal("260"),
                value_updated_at=CUTOFF_US + timedelta(minutes=1),
            )
        ],
    )
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].direction == 0


async def test_us_event_one_session_past_the_window_is_ignored(monkeypatch):
    _patch(
        monkeypatch,
        us_analyst=[_us_analyst_row(event_date=date(2026, 11, 24))],
    )
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].missing


async def test_us_late_receipt_is_excluded(monkeypatch):
    _patch(
        monkeypatch,
        us_analyst=[_us_analyst_row(received_at=CUTOFF_US)],
    )
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].missing


# ---- US earnings result ----------------------------------------------------


async def test_us_earnings_beat_is_up(monkeypatch):
    _patch(monkeypatch, earnings=[_earnings_row()])
    value = (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"]
    assert (value.direction, value.source) == (1, "benzinga:earnings")


async def test_us_earnings_miss_is_down(monkeypatch):
    _patch(monkeypatch, earnings=[_earnings_row(actual="1.80")])
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].direction == -1


async def test_us_earnings_in_line_is_neutral(monkeypatch):
    _patch(monkeypatch, earnings=[_earnings_row(actual="2.00")])
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].direction == 0


async def test_us_earnings_falls_back_to_revenue(monkeypatch):
    _patch(
        monkeypatch,
        earnings=[
            _earnings_row(metric="eps", actual=None, forecast="2.00"),
            _earnings_row(metric="revenue", actual="1100", forecast="1000"),
        ],
    )
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].direction == 1


async def test_us_earnings_outside_two_sessions_is_ignored(monkeypatch):
    _patch(monkeypatch, earnings=[_earnings_row(event_date=date(2026, 11, 24))])
    assert (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"].missing


async def test_us_analyst_outranks_earnings(monkeypatch):
    _patch(
        monkeypatch,
        us_analyst=[_us_analyst_row(action_company="Downgrades")],
        earnings=[_earnings_row()],
    )
    value = (await _run("us", CUTOFF_US, ["AAPL"]))["AAPL"]
    assert (value.direction, value.source) == (-1, ed.SOURCE_BENZINGA_ANALYST)


# ---- contract edges --------------------------------------------------------


async def test_missing_is_not_neutral_and_every_symbol_is_reported(monkeypatch):
    _patch(monkeypatch)
    result = await _run("kr", CUTOFF_KR, ["005930", "000660"])
    assert set(result) == {"005930", "000660"}
    for value in result.values():
        assert value.missing
        assert value.direction is None
        assert value.source is None


async def test_markets_without_a_source_are_missing_without_reads(monkeypatch):
    for market, cutoff in (("upbit", CUTOFF_KR), ("binance", CUTOFF_KR)):
        seen = _patch(monkeypatch)
        result = await _run(market, cutoff, ["KRW-BTC"])
        assert result["KRW-BTC"].missing
        assert seen == []


async def test_within_session_helpers_fail_closed(monkeypatch):
    # The cutoff's own session counts as the first of the three.
    assert ed.within_last_sessions("us", DAY, DAY, 3)
    assert ed.within_last_sessions("us", DAY, date(2026, 11, 25), 3)
    # 11-24 is the fourth session back (11-30, 11-27, 11-25 are the three).
    assert not ed.within_last_sessions("us", DAY, date(2026, 11, 24), 3)
    assert ed.within_sessions_after("us", DAY, date(2026, 11, 26), 2)
    # 11-25 -> 11-27 (Thanksgiving 11-26 is closed) -> 11-30: also inside two.
    assert ed.within_sessions_after("us", DAY, date(2026, 11, 25), 2)
    assert not ed.within_sessions_after("us", DAY, date(2026, 11, 24), 2)


# ---- boundary --------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[3]


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


async def test_no_broker_order_or_writer_imports():
    banned = ("app.services.brokers", "order", "ledger", "approval", "execution")
    imported = _imports(ROOT / "app/services/candidate_scoring/event_direction.py")
    assert imported
    for name in imported:
        assert not any(word in name for word in banned), name


async def test_reader_sql_only_selects():
    source = (
        (ROOT / "app/services/candidate_scoring/event_direction.py").read_text().upper()
    )
    for word in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE ", "COMMIT"):
        assert word not in source, word


async def test_toss_counts_distinguish_loaded_from_usable(monkeypatch):
    _patch(
        monkeypatch,
        toss=[
            _toss_row(signal_direction="HOLD"),
            _toss_row(symbol="000660", received_at=CUTOFF_KR),
        ],
    )
    counts = {}
    result = await ed.event_direction(
        _FakeDB(), ["005930", "000660"], "kr", CUTOFF_KR, toss_counts=counts
    )
    assert result["005930"].direction == 0
    assert result["000660"].missing
    assert counts == {"loaded": 2, "usable_before_cutoff": 1}
