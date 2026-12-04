"""hk 8438: plan-priority level tier and the tape view's ranked list.

Covers the pure ordering (reduce plan before buy rows, buy by scoring rank), the
041510-style case the tape view exists for (a reduce plan that must reach the
40-symbol KIS book tape while 38 holdings and the fixed list are also present),
and ``tape_targets`` against fakes (failing origins are reported, the rest count,
NXT eligibility is read for KR only).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.services.research_candles import session_minutes_collector as sc

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 4, 1, 0, tzinfo=UTC)


def _plan(symbol: str, *, side: str = "buy", rank: int | None = None, state="active"):
    return {
        "symbol": symbol,
        "side": side,
        "scoring_rank": rank,
        "state": state,
    }


# ------------------------------------------------------------- level priority --


def test_reduce_plans_come_before_buy_plans_and_buys_by_scoring_rank() -> None:
    plans = [
        _plan("000100", side="buy", rank=3),
        _plan("000200", side="buy", rank=1),
        _plan("041510", side="reduce", rank=None),
        _plan("000300", side="buy", rank=None),
        _plan("000050", side="reduce", rank=7),
    ]

    order = sc.level_plan_priority(plans, "kr")

    assert order == ["000050", "041510", "000200", "000100", "000300"]


def test_watch_rows_and_repeated_symbols_are_handled() -> None:
    plans = [
        _plan("000100", side="buy", rank=5, state="watch"),
        _plan("000200", side="buy", rank=2),
        # the same symbol again, as a reduce row: its best position wins
        _plan("000200", side="reduce", rank=9),
    ]

    assert sc.level_plan_priority(plans, "kr") == ["000200"]


def test_plan_priority_is_not_alphabetical_under_a_tier_budget() -> None:
    """Budget 1 used to keep the alphabetically first buy; the reduce plan wins now."""
    plans = [_plan("000100", side="buy", rank=1), _plan("041510", side="reduce")]
    ordered = sc.level_plan_priority(plans, "kr")

    selection = sc.select_tiered(
        [sc.TierSpec("level_plans", ordered, budget=1, spill=False)], max_symbols=150
    )

    assert selection.selected == ["041510"]
    assert selection.cuts == [
        {"symbol": "000100", "tier": "level_plans", "reason": "budget_cut"}
    ]


# ----------------------------------------------------------------- tape order --


def test_tape_keeps_a_reduce_plan_within_limit_40_with_38_holdings() -> None:
    holdings = [f"{n:06d}" for n in range(1000, 1038)]  # 38 held symbols
    fixed = ["069500", "229200"]
    level_plans = sc.level_plan_priority(
        [_plan("041510", side="reduce"), _plan("000100", side="buy", rank=1)], "kr"
    )

    ordered = sc.tape_priority(
        "kr",
        level_plans=level_plans,
        held=holdings,
        fixed=fixed,
        scoring=["000200"],
    )
    head = ordered[:40]

    assert ordered[0] == ("041510", "level_plans")
    assert ("041510", "level_plans") in head
    assert head[1] == ("000100", "level_plans")
    assert len(head) == 40
    assert ("000200", "candidate_scoring") not in head  # scoring is last


def test_tape_order_is_level_plans_then_held_then_fixed_then_scoring() -> None:
    ordered = sc.tape_priority(
        "kr",
        level_plans=["000100"],
        held=["000200", None, ""],
        fixed=["000300", "000200"],  # 000200 already named by held
        scoring=["000400", "000100"],  # 000100 already a plan
    )

    assert ordered == [
        ("000100", "level_plans"),
        ("000200", "held"),
        ("000300", "fixed_list"),
        ("000400", "candidate_scoring"),
    ]


def test_tape_symbols_are_normalized_and_us_uses_db_format() -> None:
    kr = sc.tape_priority("kr", level_plans=[], held=["41510"], fixed=[], scoring=[])
    us = sc.tape_priority("us", level_plans=[], held=["BRK/B"], fixed=[], scoring=[])

    assert kr == [("041510", "held")]
    assert us == [("BRK.B", "held")]


# ------------------------------------------------------------- tape_targets --


class _Session:
    def __init__(self) -> None:
        self.rollbacks = 0

    async def rollback(self) -> None:
        self.rollbacks += 1


class _Kis:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    async def fetch_my_stocks(self) -> list[dict[str, Any]]:
        if self.fail:
            raise RuntimeError("provider detail that must not leak")
        return [{"pdno": "000900"}]

    async def fetch_my_us_stocks(self) -> list[dict[str, Any]]:
        return [{"ovrs_pdno": "BRK/B"}]


@pytest.fixture
def _sources(monkeypatch: pytest.MonkeyPatch):
    async def _no_manual(self, **kwargs):
        return []

    monkeypatch.setattr(
        "app.services.manual_holdings_service.ManualHoldingsService.get_holdings_by_user",
        _no_manual,
    )

    async def _plans(session, market):
        return ["041510", "000100"]

    async def _scoring(*, session, market, now, top_n):
        return ["000200"], None

    async def _nxt(session, symbols):
        return {symbol for symbol in symbols if symbol != "000200"}

    monkeypatch.setattr(sc, "level_plan_symbols", _plans)
    monkeypatch.setattr(sc, "candidate_scoring_symbols", _scoring)
    monkeypatch.setattr(sc, "load_nxt_eligible", _nxt)


@pytest.mark.asyncio
async def test_tape_targets_ranks_the_four_origins_and_reads_nxt_for_kr(_sources):
    tape = await sc.tape_targets(
        market="kr",
        session=_Session(),
        kis=_Kis(),
        user_id=1,
        fixed_symbols_raw="069500",
        now=NOW,
    )

    assert tape.entries == [
        ("041510", "level_plans"),
        ("000100", "level_plans"),
        ("000900", "held"),
        ("069500", "fixed_list"),
        ("000200", "candidate_scoring"),
    ]
    assert tape.nxt_eligible == {"041510", "000100", "000900", "069500"}
    assert tape.errors == []
    assert tape.scoring_reason is None


@pytest.mark.asyncio
async def test_a_failing_holdings_origin_is_reported_and_the_rest_count(_sources):
    session = _Session()
    tape = await sc.tape_targets(
        market="kr",
        session=session,
        kis=_Kis(fail=True),
        user_id=1,
        fixed_symbols_raw="069500",
        now=NOW,
    )

    assert {"origin": "kis_holdings", "error_class": "RuntimeError"} in tape.errors
    assert [symbol for symbol, _ in tape.entries] == [
        "041510",
        "000100",
        "069500",
        "000200",
    ]
    # the message of the failing read never reaches the report
    assert all("must not leak" not in str(item) for item in tape.errors)


@pytest.mark.asyncio
async def test_us_tape_has_no_nxt_lookup_and_uses_db_symbols(
    monkeypatch: pytest.MonkeyPatch, _sources
):
    async def _us_plans(session, market):
        return ["AAPL"]

    async def _boom(session, symbols):  # pragma: no cover - must not run for US
        raise AssertionError("US tape must not read NXT eligibility")

    monkeypatch.setattr(sc, "level_plan_symbols", _us_plans)
    monkeypatch.setattr(sc, "load_nxt_eligible", _boom)

    tape = await sc.tape_targets(
        market="us",
        session=_Session(),
        kis=_Kis(),
        user_id=1,
        fixed_symbols_raw="SPY",
        now=NOW,
    )

    assert tape.nxt_eligible is None
    assert tape.entries[0] == ("AAPL", "level_plans")
    assert ("BRK.B", "held") in tape.entries


@pytest.mark.asyncio
async def test_a_failing_nxt_lookup_leaves_eligibility_unknown(
    monkeypatch: pytest.MonkeyPatch, _sources
):
    async def _nxt_fail(session, symbols):
        raise RuntimeError("db detail")

    monkeypatch.setattr(sc, "load_nxt_eligible", _nxt_fail)
    session = _Session()

    tape = await sc.tape_targets(
        market="kr",
        session=session,
        kis=_Kis(),
        user_id=1,
        fixed_symbols_raw="069500",
        now=NOW,
    )

    assert tape.nxt_eligible is None
    assert {"origin": "nxt_eligibility", "error_class": "RuntimeError"} in tape.errors
    assert session.rollbacks >= 1
