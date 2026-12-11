"""hk 6299: tiered budgets for the session-minute collector.

Order: fixed (holdings + fixed list, never cut) > intraday promotion (hk 6154 KR
first captures, hk 6510 US first captures) > pre-open screener snapshot > pick log
remainder, under one run cap. Unused budget spills to the next tier; symbols cut by a tier are reported
with that tier and the closed reason ``budget_cut``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.core.config import Settings
from app.services.invest_momentum_events import intraday
from app.services.research_candles import session_minutes_collector as sc
from app.services.research_candles.session_minutes_collector import TierSpec

pytestmark = pytest.mark.unit

NOW = datetime(2026, 11, 25, 6, 10, tzinfo=UTC)  # 15:10 KST
CAPTURED_0905 = datetime(2026, 11, 25, 0, 5, 11, tzinfo=UTC)  # 09:05:11 KST


def _syms(start: int, count: int) -> list[str]:
    return [f"{start + i:06d}" for i in range(count)]


def _mover(symbol: str, rank: int, captured=CAPTURED_0905):
    return SimpleNamespace(
        symbol=symbol,
        name=None,
        market="kr",
        surface="domestic_market_stock_default",
        snapshot_at=captured,
        trade_type="KRX",
        market_type="ALL",
        order_type="up",
        rank=rank,
        change_rate=None,
        trade_value=None,
    )


def _us_mover(symbol: str, rank: int, captured=CAPTURED_0905):
    """A US ``invest_momentum_event_snapshots`` row (hk 6510/6554 fields)."""
    return SimpleNamespace(
        symbol=symbol,
        snapshot_at=captured,
        rank=rank,
        trade_value=Decimal("5000000"),
        asset_type="common_stock",
    )


class _Result:
    def __init__(self, values):
        self._values = list(values)

    def scalars(self):
        return self

    def all(self):
        return list(self._values)

    def mappings(self):
        return self

    def one_or_none(self):
        return self._values[0] if self._values else None

    def first(self):
        return self._values[0] if self._values else None


class _Session:
    """Dispatches by statement text: first captures, minute rows today, pick log."""

    def __init__(
        self,
        pick=(),
        movers=(),
        have_today=(),
        us_earliest=(),
        scoring_run=None,
        watchlist=(),
    ):
        self.pick = list(pick)
        self.movers = list(movers)
        self.have_today = list(have_today)
        self.us_earliest = list(us_earliest)
        self.scoring_run = scoring_run
        self.watchlist = list(watchlist)
        self.statements: list[str] = []
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, statement, params=None):
        text = str(statement)
        self.statements.append(text)
        self.calls.append((text, params or {}))
        if "public.level_plan_batches" in text:
            return _Result([])
        if "review.candidate_scoring_runs" in text:
            return _Result([self.scoring_run] if self.scoring_run else [])
        if "operator_watchlist_current" in text:
            return _Result(self.watchlist)
        if "invest_momentum_event_snapshots" in text:
            return _Result(self.movers)
        if "kr_candles_1m" in text:
            return _Result(self.have_today)
        if "us_candles_1m" in text:
            return _Result(self.us_earliest)
        return _Result(self.pick)

    async def rollback(self):
        pass


class _Kis:
    def __init__(self, kr=(), us=()):
        self.kr = list(kr)
        self.us = list(us)

    async def fetch_my_stocks(self):
        return [{"pdno": s} for s in self.kr]

    async def fetch_my_us_stocks(self):
        return [{"ovrs_pdno": s} for s in self.us]


@pytest.fixture(autouse=True)
def _no_manual_holdings(monkeypatch):
    import app.services.manual_holdings_service as manual_module

    class _Manual:
        def __init__(self, session):
            pass

        async def get_holdings_by_user(self, user_id, market_type=None):
            return []

    monkeypatch.setattr(manual_module, "ManualHoldingsService", _Manual)


async def _targets(
    *,
    session,
    kis,
    market="kr",
    fixed="069500,229200",
    screener=(),
    screener_top_n=80,
    max_symbols=150,
    **kwargs,
):
    async def snapshot(**call):
        rows = [{"symbol": s, "rank": i} for i, s in enumerate(screener, start=1)]
        return {"results": rows[: call["limit"]]}

    params = {
        "market": market,
        "session": session,
        "kis": kis,
        "user_id": 1,
        "fixed_symbols_raw": fixed,
        "now": NOW,
        "screener_top_n": screener_top_n,
        "max_symbols": max_symbols,
        "snapshot_fn": snapshot,
        "presets_fn": lambda _market: [
            SimpleNamespace(id="alpha", availability="active")
        ],
    }
    params.update(kwargs)
    return await sc.build_targets(**params)


def _tier(targets, name):
    return next(t for t in targets.tiers if t.tier == name)


# ------------------------------------------------- pure selector (select_tiered)


def test_budgeted_tier_takes_its_budget_in_order_and_cuts_the_rest() -> None:
    selection = sc.select_tiered(
        [TierSpec("a", [1, 2, 3, 4, 5], budget=3), TierSpec("b", [6, 7], budget=None)],
        10,
    )
    assert selection.selected == [1, 2, 3, 6, 7]
    assert selection.cuts == [
        {"symbol": 4, "tier": "a", "reason": "budget_cut"},
        {"symbol": 5, "tier": "a", "reason": "budget_cut"},
    ]
    assert selection.truncated == {"a": 2}


def test_unused_budget_carries_to_the_next_tier() -> None:
    selection = sc.select_tiered(
        [TierSpec("a", [1], budget=3), TierSpec("b", [2, 3, 4, 5], budget=1)], 10
    )
    # a takes 1 of 3 -> 2 spill to b, which allows 1 + 2 = 3
    assert selection.selected == [1, 2, 3, 4]
    assert [t.allowance for t in selection.tiers] == [3, 3]
    assert selection.cuts == [{"symbol": 5, "tier": "b", "reason": "budget_cut"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("market", "expected_markets", "plans", "expected_symbols"),
    [
        (
            "kr",
            ("kr", "kr_nxt"),
            {
                "kr": [
                    {"symbol": "005930", "state": "active", "side": "buy"},
                    {"symbol": "000001", "state": "watch", "side": "buy"},
                ],
                "kr_nxt": [{"symbol": "041510", "state": "active", "side": "reduce"}],
            },
            ["041510", "005930"],
        ),
        (
            "us",
            ("us", "us_day"),
            {
                "us": [{"symbol": "BRK.B", "state": "active", "side": "buy"}],
                "us_day": [{"symbol": "NVDA", "state": "active", "side": "reduce"}],
            },
            ["NVDA", "BRK.B"],
        ),
    ],
)
async def test_active_level_plans_are_an_isolated_tier_after_on_demand(
    monkeypatch, market, expected_markets, plans, expected_symbols
) -> None:
    from app.services.level_plans import service as level_plan_service

    calls = []

    async def read_current_v2(session, plan_market, *, state=None):
        calls.append((plan_market, state))
        # The read service returns only the latest batch. A symbol present only
        # in an older batch is therefore absent from this payload.
        return {"plans": plans.get(plan_market, [])}

    class _Requests:
        async def pending(self, market, now):
            return []

    monkeypatch.setattr(level_plan_service, "read_current_v2", read_current_v2)
    targets = await _targets(
        session=_Session(),
        kis=_Kis(),
        market=market,
        fixed="",
        request_store=_Requests(),
        on_demand_budget=0,
        level_plans_budget=1,
    )

    assert calls == [(plan_market, "active") for plan_market in expected_markets]
    assert _tier(targets, "level_plans").budget == 1
    assert _tier(targets, "level_plans").selected == 1
    assert _tier(targets, "level_plans").cut == 1
    assert _tier(targets, "candidate_scoring").allowance == 60
    assert targets.cuts == [
        {
            "symbol": expected_symbols[1],
            "tier": "level_plans",
            "reason": "budget_cut",
        }
    ]
    assert targets.symbols == [expected_symbols[0]]
    assert [tier.tier for tier in targets.tiers[:3]] == [
        "fixed",
        "on_demand",
        "level_plans",
    ]


def test_exempt_tier_is_never_cut_but_consumes_the_run_cap() -> None:
    selection = sc.select_tiered(
        [
            TierSpec("fixed", [1, 2, 3, 4], budget=2, exempt=True),
            TierSpec("b", [5, 6], budget=None),
        ],
        3,
    )
    assert selection.selected == [1, 2, 3, 4]
    assert selection.cuts == [
        {"symbol": 5, "tier": "b", "reason": "budget_cut"},
        {"symbol": 6, "tier": "b", "reason": "budget_cut"},
    ]
    fixed = selection.tiers[0]
    assert (fixed.budget, fixed.allowance, fixed.selected, fixed.cut) == (2, None, 4, 0)


def test_protected_symbols_are_kept_past_the_budget_but_not_the_cap() -> None:
    tiers = [TierSpec("m", [1, 2, 3, 4], budget=1, protected=frozenset({1, 2}))]
    assert sc.select_tiered(tiers, 10).selected == [1, 2]
    assert sc.select_tiered(tiers, 1).selected == [1]  # the cap still binds


def test_a_symbol_cut_by_one_tier_stays_eligible_for_a_lower_tier() -> None:
    selection = sc.select_tiered(
        [TierSpec("a", [1, 2], budget=1), TierSpec("b", [2], budget=None)], 10
    )
    assert selection.selected == [1, 2]
    assert selection.cuts == []
    assert selection.truncated == {}


def test_select_with_cap_is_still_cap_only() -> None:
    kept, truncated = sc.select_with_cap([("x", [1, 2, 3]), ("y", [4])], 2)
    assert kept == [1, 2] and truncated == {"x": 1, "y": 1}


# --------------------------------------------- build_targets (KR and US tiers)


@pytest.mark.asyncio
async def test_resembling_11_25_keeps_the_benchmarks_and_early_movers_and_cuts_by_rank() -> (
    None
):
    """Acceptance 1: 48 holdings + 2 benchmarks fill the fixed budget; 45 movers
    captured in one 09:05 run (005380 and 307950 first); 80 screener candidates; 30
    pick-log symbols; cap 150."""
    holdings = _syms(200000, 48)
    mover_symbols = ["005380", "307950", *_syms(310000, 43)]
    movers = [_mover(s, rank=i + 1) for i, s in enumerate(mover_symbols)]
    screener = _syms(100000, 80)
    pick = _syms(400000, 30)
    targets = await _targets(
        session=_Session(pick=pick, movers=movers),
        kis=_Kis(kr=holdings),
        screener=screener,
    )
    for symbol in ("005380", "307950", "069500", "229200"):
        assert symbol in targets.symbols, symbol
    assert len(targets.symbols) == 150
    # movers: budget 40 (fixed used exactly 50, no spill); ranks 41-45 are cut
    cut_movers = [c["symbol"] for c in targets.cuts if c["tier"] == "intraday_movers"]
    assert cut_movers == mover_symbols[40:]
    assert targets.truncated == {
        "intraday_movers": 5,
        "screener_snapshot": 20,
        "screener_pick_log": 30,
    }
    assert _tier(targets, "intraday_movers").selected == 40
    assert _tier(targets, "screener_snapshot").selected == 60
    assert _tier(targets, "screener_pick_log").selected == 0


@pytest.mark.asyncio
async def test_unused_fixed_budget_spills_to_the_intraday_tier() -> None:
    """Acceptance 1 (spill): the fixed tier uses 2 of 50, so 48 spill to movers."""
    movers = [_mover(s, rank=i + 1) for i, s in enumerate(_syms(310000, 60))]
    targets = await _targets(session=_Session(movers=movers), kis=_Kis())
    tier = _tier(targets, "intraday_movers")
    assert (tier.budget, tier.allowance, tier.selected, tier.cut) == (40, 88, 60, 0)
    assert "intraday_movers" not in targets.truncated


@pytest.mark.asyncio
async def test_holdings_are_never_cut_even_when_they_exceed_the_fixed_budget() -> None:
    """Acceptance 2: 60 holdings exceed the fixed budget of 50 and even a cap of 20."""
    holdings = _syms(200000, 60)
    movers = [_mover(s, rank=i + 1) for i, s in enumerate(_syms(310000, 10))]
    targets = await _targets(
        session=_Session(movers=movers),
        kis=_Kis(kr=holdings),
        max_symbols=20,
    )
    assert set(holdings) <= set(targets.symbols)
    assert "069500" in targets.symbols and "229200" in targets.symbols
    assert all(c["symbol"] not in holdings for c in targets.cuts)
    assert _tier(targets, "fixed").cut == 0
    # the exempt tier already used the whole cap: every mover is cut, nothing else
    # is listed (the screener and pick log have no candidates in this fixture)
    assert {c["tier"] for c in targets.cuts} == {"intraday_movers"}
    assert len(targets.cuts) == 10


@pytest.mark.asyncio
async def test_a_mover_with_rows_today_is_not_demoted_by_the_budget() -> None:
    """Stickiness: rank 45 is already collected today, so it keeps its place."""
    mover_symbols = _syms(310000, 45)
    movers = [_mover(s, rank=i + 1) for i, s in enumerate(mover_symbols)]
    sticky = mover_symbols[44]
    targets = await _targets(
        session=_Session(movers=movers, have_today=[sticky]),
        kis=_Kis(kr=_syms(200000, 48)),
    )
    assert sticky in targets.symbols
    cut_movers = [c["symbol"] for c in targets.cuts if c["tier"] == "intraday_movers"]
    assert cut_movers == mover_symbols[39:44]  # ranks 40-44 go instead
    assert sticky not in targets.backfill  # it already has rows: no earlier page


@pytest.mark.asyncio
async def test_a_holding_that_is_also_a_protected_mover_does_not_raise_the_budget() -> (
    None
):
    """A protected symbol the fixed tier already took is not an intraday candidate,
    so it must not lift the intraday allowance (it would ratchet run after run)."""
    holdings = _syms(200000, 50)  # fixed tier = 50 exactly, no spill
    held_movers = holdings[:5]  # 5 holdings that are also movers with rows today
    protected = _syms(310000, 40)  # 40 other movers already collected today
    unprotected = _syms(311000, 10)  # 10 movers with no rows yet
    ordered = [*held_movers, *protected, *unprotected]
    movers = [_mover(s, rank=i + 1) for i, s in enumerate(ordered)]
    targets = await _targets(
        session=_Session(movers=movers, have_today=[*held_movers, *protected]),
        kis=_Kis(kr=holdings),
        fixed="",
    )
    tier = _tier(targets, "intraday_movers")
    assert (tier.budget, tier.allowance, tier.selected, tier.cut) == (40, 40, 40, 10)
    assert set(protected) <= set(targets.symbols)
    assert not set(unprotected) & set(targets.symbols)
    assert sorted(c["symbol"] for c in targets.cuts) == sorted(unprotected)


@pytest.mark.asyncio
async def test_promotion_order_is_earliest_capture_then_best_rank() -> None:
    later = datetime(2026, 11, 25, 0, 10, tzinfo=UTC)
    movers = [
        _mover("000001", rank=1, captured=later),  # best rank, but captured later
        _mover("000002", rank=5, captured=CAPTURED_0905),
        _mover("000003", rank=2, captured=CAPTURED_0905),
    ]
    targets = await _targets(
        session=_Session(movers=movers),
        kis=_Kis(),
        fixed="",
        max_symbols=2,
        intraday_budget=2,
    )
    assert targets.symbols == ["000002", "000003"]
    assert targets.cuts == [
        {"symbol": "000001", "tier": "intraday_movers", "reason": "budget_cut"}
    ]


@pytest.mark.asyncio
async def test_candidate_scoring_adds_ranked_buys_sell_board_and_watchlist_then_cuts() -> (
    None
):
    session = _Session(
        scoring_run={
            "stored_at": NOW,
            "payload": {
                "buy": [
                    {"symbol": "000101", "rank": 1},
                    {"symbol": "000102", "rank": 2},
                    {"symbol": "000103", "rank": 3},
                    {"symbol": "000104", "rank": None},
                ],
                "sell": [{"symbol": "000201", "rank": 1}],
                "cash_raising": [{"symbol": "000202", "rank": 1}],
            },
        },
        watchlist=["000301"],
    )
    targets = await _targets(
        session=session,
        kis=_Kis(),
        fixed="",
        screener=[],
        scoring_top_n=2,
        scoring_budget=2,
        max_symbols=20,
    )

    assert targets.symbols == ["000101", "000102"]
    assert targets.by_origin["candidate_scoring"] == 5
    assert targets.truncated == {"candidate_scoring": 3}
    assert targets.cuts == [
        {"symbol": "000201", "tier": "candidate_scoring", "reason": "budget_cut"},
        {"symbol": "000202", "tier": "candidate_scoring", "reason": "budget_cut"},
        {"symbol": "000301", "tier": "candidate_scoring", "reason": "budget_cut"},
    ]
    assert _tier(targets, "candidate_scoring").selected == 2
    assert all(
        statement.lstrip().upper().startswith("SELECT")
        for statement in session.statements
    )


@pytest.mark.asyncio
async def test_missing_candidate_scoring_run_is_reported_as_empty_tier() -> None:
    targets = await _targets(
        session=_Session(), kis=_Kis(), fixed="", screener=[], max_symbols=10
    )

    report = sc.targets_report(targets)
    scoring = next(
        t for t in report["targets_tiers"] if t["tier"] == "candidate_scoring"
    )
    assert scoring == {
        "tier": "candidate_scoring",
        "budget": 60,
        "allowance": 60,
        "candidates": 0,
        "selected": 0,
        "cut": 0,
        "reason": "no_scoring_run",
    }
    assert targets.errors == []


@pytest.mark.asyncio
async def test_stale_candidate_scoring_run_is_empty_but_watchlist_remains() -> None:
    targets = await _targets(
        session=_Session(
            scoring_run={
                "stored_at": NOW - timedelta(days=1, seconds=1),
                "payload": {"buy": [{"symbol": "000101", "rank": 1}]},
            },
            watchlist=["000301"],
        ),
        kis=_Kis(),
        fixed="",
        screener=[],
    )

    assert targets.by_origin["candidate_scoring"] == 1
    assert "000101" not in targets.symbols
    assert "000301" in targets.symbols
    scoring = next(
        t
        for t in sc.targets_report(targets)["targets_tiers"]
        if t["tier"] == "candidate_scoring"
    )
    assert scoring["reason"] == "scoring_run_stale"


@pytest.mark.asyncio
async def test_us_selects_the_fixed_defaults_and_its_own_movers_tier(
    monkeypatch,
) -> None:
    """hk 6510 acceptance 3: US keeps its fixed defaults and gains the movers tier.

    The first-capture read is US-scoped (``market='us'``, ET trading day), so a KR
    capture never promotes a US symbol.
    """
    calls: list[object] = []
    real_rows = intraday.us_mover_rows_today

    async def _rows(session, trading_date):
        calls.append(trading_date)
        return await real_rows(session, trading_date)

    monkeypatch.setattr(intraday, "us_mover_rows_today", _rows)
    session = _Session(pick=["AAPL"], movers=[_us_mover("DELL", rank=1)])
    targets = await _targets(
        market="us",
        session=session,
        kis=_Kis(us=[]),
        fixed="SPY,QQQ,SMH",
        screener=["MSFT"],
    )
    assert {"SPY", "QQQ", "SMH"} <= set(targets.symbols)
    assert "intraday_movers" in [t.tier for t in targets.tiers]
    assert targets.by_origin["intraday_movers"] == 1
    assert "DELL" in targets.symbols
    # US-scoped first captures on the ET trading day: NOW is 2026-11-25 06:10 UTC
    # = 01:10 ET on the 25th (the ET calendar date of that instant).
    assert calls == [NOW.astimezone(ZoneInfo("America/New_York")).date()]


@pytest.mark.asyncio
async def test_us_backfill_retries_until_the_earliest_bar_reaches_the_session_start(
    monkeypatch,
) -> None:
    """hk 6510 r2: a failed earlier page must stay eligible for the next run.

    US backfill completion is the earliest bar of today vs 04:00 ET, not row
    presence: a mover that only has the newest page (09:30 ET) is retried, one
    whose earliest bar is the session start is done.
    """

    # NOW is 2026-11-25 06:10 UTC = 01:10 ET on the 25th, so that ET day's open is
    # 04:00 ET = 09:00 UTC on the 25th.
    session_start_utc = datetime(2026, 11, 25, 9, 0, tzinfo=UTC)
    session = _Session(
        movers=[_us_mover("DELL", rank=1), _us_mover("URBN", rank=2)],
        us_earliest=[
            ("DELL", session_start_utc),  # paged back to the open: done
            ("URBN", datetime(2026, 11, 25, 14, 30, tzinfo=UTC)),  # 09:30 ET only
        ],
    )
    targets = await _targets(
        market="us", session=session, kis=_Kis(us=[]), fixed="SPY", screener=[]
    )
    assert set(targets.symbols) == {"SPY", "DELL", "URBN"}
    assert targets.backfill == ["URBN"]


@pytest.mark.asyncio
async def test_us_backfill_completion_counts_only_kis_bars(monkeypatch) -> None:
    """hk 6510 r4: Toss day-market bars (same session_date, earlier times) must not
    make a mover look backfilled when no KIS page ever reached 04:00 ET."""

    session = _Session(movers=[_us_mover("DELL", rank=1)], us_earliest=[])
    await _targets(
        market="us", session=session, kis=_Kis(us=[]), fixed="SPY", screener=[]
    )
    (sql,) = [s for s in session.statements if "us_candles_1m" in s]
    assert "source = 'KIS'" in sql
    assert "exchange IN ('NASD', 'NYSE', 'AMEX')" in sql


@pytest.mark.asyncio
async def test_report_lists_every_cut_with_tier_and_reason() -> None:
    """Acceptance 3 (collector side): the run report carries tier counts and cuts."""
    movers = [_mover(s, rank=i + 1) for i, s in enumerate(_syms(310000, 45))]
    targets = await _targets(
        session=_Session(movers=movers), kis=_Kis(kr=_syms(200000, 48))
    )
    report = sc.targets_report(targets)
    assert report["targets_truncated_total"] == sum(
        report["targets_truncated"].values()
    )
    assert len(report["targets_cuts"]) == report["targets_truncated_total"] == 5
    assert all(
        set(c) == {"symbol", "tier", "reason"} and c["reason"] == "budget_cut"
        for c in report["targets_cuts"]
    )
    tiers = {t["tier"]: t for t in report["targets_tiers"]}
    assert set(tiers) == {
        "fixed",
        "level_plans",
        "candidate_scoring",
        "intraday_movers",
        "screener_snapshot",
        "screener_pick_log",
    }
    assert tiers["intraday_movers"] == {
        "tier": "intraday_movers",
        "budget": 40,
        "allowance": 40,
        "candidates": 45,
        "selected": 40,
        "cut": 5,
    }
    assert report["targeted_symbols"] == targets.symbols


def test_settings_defaults_are_the_benchmarks_and_the_tier_budgets() -> None:
    fields = Settings.model_fields
    assert fields["SESSION_MINUTES_FIXED_SYMBOLS_KR"].default == "069500,229200"
    assert fields["SESSION_MINUTES_FIXED_SYMBOLS_US"].default == "SPY,QQQ,SMH"
    assert fields["SESSION_MINUTES_BUDGET_FIXED"].default == 50
    assert fields["SESSION_MINUTES_BUDGET_INTRADAY"].default == 40
    assert fields["SESSION_MINUTES_BUDGET_SCREENER"].default == 60
    assert fields["SESSION_MINUTES_BUDGET_LEVEL_PLANS"].default == 20
    assert fields["SESSION_MINUTES_MAX_SYMBOLS_KR"].default == 150


@pytest.mark.asyncio
async def test_production_kr_fixed_list_is_reported_as_targets() -> None:
    targets = await _targets(session=_Session(), kis=_Kis(), fixed="069500,229200")

    assert {"069500", "229200"} <= set(targets.symbols)
    assert _tier(targets, "fixed").cut == 0
    assert not {"069500", "229200"} & {cut["symbol"] for cut in targets.cuts}


def test_fixed_list_report_marks_env_override_and_keeps_effective_symbols() -> None:
    from scripts.collect_session_minutes import _fixed_list_report

    default = _fixed_list_report(
        market="kr", raw="069500,229200", configured_fields=set()
    )
    override = _fixed_list_report(
        market="kr",
        raw="000001,229200",
        configured_fields={"SESSION_MINUTES_FIXED_SYMBOLS_KR"},
    )

    assert default == {
        "fixed_list_source": "default",
        "fixed_list_symbols": ["069500", "229200"],
    }
    assert override == {
        "fixed_list_source": "env",
        "fixed_list_symbols": ["000001", "229200"],
    }


def test_settings_fields_set_tracks_fixed_list_env_source(monkeypatch) -> None:
    from app.core.config import Settings

    field = "SESSION_MINUTES_FIXED_SYMBOLS_KR"
    monkeypatch.delenv(field, raising=False)
    default_settings = Settings(_env_file=None)
    assert field not in default_settings.model_fields_set

    monkeypatch.setenv(field, "069500,229200")
    env_settings = Settings(_env_file=None)
    assert field in env_settings.model_fields_set


def test_collector_cli_module_imports_and_keeps_its_arguments() -> None:
    from scripts import collect_session_minutes as cli

    args = cli._parse_args(["--market", "kr", "--dry-run"])
    assert args.market == "kr" and args.dry_run is True and args.symbols is None


@pytest.mark.asyncio
async def test_on_demand_has_its_own_budget_between_fixed_and_scoring():
    from unittest.mock import AsyncMock

    from app.services.research_candles.minute_requests import RequestKey, RequestRecord

    queued = [
        RequestRecord(
            key=RequestKey(market="kr", symbol=s, venue="KRX", session="KRX_REGULAR"),
            state="queued",
            requested_at=NOW,
        )
        for s in ("200002", "200001")
    ]
    store = AsyncMock()
    store.pending.return_value = queued
    targets = await _targets(
        session=_Session(),
        kis=_Kis(),
        fixed="069500",
        request_store=store,
        on_demand_budget=1,
    )
    assert [tier.tier for tier in targets.tiers[:4]] == [
        "fixed",
        "on_demand",
        "level_plans",
        "candidate_scoring",
    ]
    assert targets.requests == queued[:1]
    assert targets.on_demand_only == {"200002"}
    assert targets.cuts == [
        {"symbol": "200001", "tier": "on_demand", "reason": "budget_cut"}
    ]
    assert _tier(targets, "on_demand").allowance == 1
