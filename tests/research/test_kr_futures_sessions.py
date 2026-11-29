import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from research.kr_futures_sessions import cli
from research.kr_futures_sessions.engine import (
    Bar,
    SessionScope,
    roll_carry_status,
    score_sessions,
    size_contracts,
)


def _bars(segment: str = "FUT_DAY", *, count: int = 30) -> list[Bar]:
    start = datetime(2024, 11, 1, 0, 0, tzinfo=UTC)
    bars = []
    for index in range(count):
        price = Decimal(100 + index)
        bars.append(
            Bar(
                time_utc=start + timedelta(minutes=index),
                symbol="MF200.2412",
                session_date=date(2024, 11, 1),
                session_segment=segment,  # type: ignore[arg-type]
                roll_state="front",
                open=price,
                high=price,
                low=price,
                close=price,
            )
        )
    return bars


def test_scores_each_session_separately_and_does_not_claim_net_without_costs() -> None:
    day = _bars("FUT_DAY", count=420)
    night = _bars("FUT_NIGHT", count=720)
    scopes = [
        SessionScope(date(2024, 11, 1), "MF200.2412", "FUT_DAY"),
        SessionScope(date(2024, 11, 1), "MF200.2412", "FUT_NIGHT"),
    ]

    scores = score_sessions(day + night, scopes, cost_per_side_points=None)

    assert [row.status for row in scores] == ["SCORED", "SCORED"]
    assert [row.complete for row in scores] == [True, True]
    assert [row.entries for row in scores] == [1, 1]
    assert [row.gross_points for row in scores] == ["399", "699"]
    assert [row.net_points for row in scores] == [None, None]


def test_missing_night_session_is_unknown_and_never_filled() -> None:
    scope = SessionScope(date(2024, 11, 1), "MF200.2412", "FUT_NIGHT")

    score = score_sessions(_bars(), [scope], cost_per_side_points=Decimal("0.1"))[0]

    assert score.status == "UNKNOWN"
    assert score.bars == 0
    assert score.gross_points is None
    assert score.net_points is None


def test_undersized_session_stays_insufficient() -> None:
    scope = SessionScope(date(2024, 11, 1), "MF200.2412", "FUT_DAY")

    score = score_sessions(_bars(count=19), [scope], cost_per_side_points=None)[0]

    assert score.status == "INSUFFICIENT"
    assert not score.complete
    assert score.entries == 0
    assert score.net_points is None


@pytest.mark.parametrize(
    ("budget", "expected"),
    [("1000000", 1), ("999999", 0), ("2000000", 1)],
)
def test_one_contract_risk_above_budget_sizes_to_zero(
    budget: str, expected: int
) -> None:
    size = size_contracts(
        entry_price=Decimal("300"),
        stop_points=Decimal("20"),
        point_value_krw=Decimal("50000"),
        risk_budget_krw=Decimal(budget),
    )

    assert size == expected


def test_carry_requires_same_time_bars_and_measured_cost() -> None:
    timestamp = datetime(2024, 11, 1, 0, 0, tzinfo=UTC)

    assert roll_carry_status({timestamp}, {timestamp}, None) == "not studied"
    assert roll_carry_status({timestamp}, set(), Decimal("1")) == "not studied"
    assert (
        roll_carry_status({timestamp}, {timestamp}, Decimal("1"))
        == "eligible; study not run"
    )


def test_duplicate_timestamp_is_rejected_inside_one_session() -> None:
    bars = _bars(count=20)
    bars.append(bars[-1])
    scope = SessionScope(date(2024, 11, 1), "MF200.2412", "FUT_DAY")

    with pytest.raises(ValueError, match="duplicate time_utc"):
        score_sessions(bars, [scope], cost_per_side_points=None)


def test_coverage_returns_unknown_for_absent_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_rows(_statement: object, _params: dict[str, object]) -> list[object]:
        return []

    monkeypatch.setattr(cli, "_read_rows", no_rows)

    report = asyncio.run(cli.coverage(date(2024, 12, 31)))

    assert [item["status"] for item in report["sessions"]] == [
        "UNKNOWN",
        "UNKNOWN",
        "UNKNOWN",
    ]


def test_coverage_refuses_2025_or_later(monkeypatch: pytest.MonkeyPatch) -> None:
    async def must_not_read(
        _statement: object, _params: dict[str, object]
    ) -> list[object]:
        raise AssertionError("database read must not happen")

    monkeypatch.setattr(cli, "_read_rows", must_not_read)

    with pytest.raises(ValueError, match=r"sealed 2025\+"):
        asyncio.run(cli.coverage(date(2025, 1, 1)))


def test_score_refuses_until_manifest_and_look_are_sealed() -> None:
    with pytest.raises(ValueError, match="manifest is sealed"):
        asyncio.run(
            cli.score(
                date(2024, 1, 1),
                date(2024, 12, 31),
                ["MF200.2412"],
            )
        )
