"""Pure KR confirmed-signal rule tests (hk 8600). Synthetic bars only."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.services.kr_signals import rules
from app.services.kr_signals.definitions import (
    DEFINITIONS_V1,
    HIGH52,
    RS,
    SIGNALS,
    STAGES,
    UNDETERMINABLE_REASONS,
    VOL,
    Definition,
)
from app.services.kr_signals.rules import Bar, SymbolInput

pytestmark = pytest.mark.unit

START = date(2025, 1, 1)
N = 275
KST = timezone(timedelta(hours=9))
D = Decimal


def _sessions(count: int = N) -> list[date]:
    days = (START + timedelta(days=i) for i in range(count * 2))
    return [day for day in days if day.weekday() < 5][:count]


def _series(
    *,
    close: str = "100",
    high: str | None = None,
    volume: str = "1000",
    count: int = N,
    overrides: Mapping[int, Mapping[str, object]] | None = None,
    unsettled: Sequence[int] = (),
) -> dict[date, Bar]:
    """Flat bars; ``overrides`` maps a session index (negative from the end)."""
    days = _sessions(N)[-count:]
    bars: dict[date, Bar] = {}
    for index, day in enumerate(days):
        spec: dict[str, object] = {
            "close": close,
            # A real daily range, so flat synthetic bars are not read as frozen.
            "high": high or str(D(close) + 1),
            "low": str(D(close) - 1),
            "open": close,
            "volume": volume,
        }
        position = index - count
        for key in (index, position):
            if key in (overrides or {}):
                spec.update((overrides or {})[key])
        c = D(str(spec["close"]))
        bars[day] = Bar(
            session=day,
            open=D(str(spec["open"])),
            high=max(D(str(spec["high"])), c),
            low=min(D(str(spec["low"])), c),
            close=c,
            volume=D(str(spec["volume"])),
            ingested_at=datetime(2026, 1, 1, tzinfo=KST),
            settled=index not in unsettled and position not in unsettled,
        )
    return bars


def _input(symbol: str, bars: Mapping[date, Bar], **kw: bool) -> SymbolInput:
    return SymbolInput(symbol=symbol, bars=bars, **kw)


V1 = DEFINITIONS_V1


def _high52(inp: SymbolInput, definition: Definition = V1[HIGH52]) -> rules.Outcome:
    return rules.evaluate_high52(inp, _sessions(), definition)


def _vol(inp: SymbolInput, definition: Definition = V1[VOL]) -> rules.Outcome:
    return rules.evaluate_vol(inp, _sessions(), definition)


# --- high52 ------------------------------------------------------------------


def test_high52_breakout_when_the_window_high_is_today_and_close_is_near_it() -> None:
    bars = _series(overrides={-1: {"close": "110", "high": "111"}})
    outcome = _high52(_input("000001", bars))
    assert outcome.stage == "breakout"
    assert outcome.values is not None
    assert outcome.values["days_since_high"] == 0
    assert outcome.values["high_window"] == "111"
    assert outcome.values["pct"] == "-0.009009"


def test_high52_near_when_the_high_is_old_and_close_is_within_five_percent() -> None:
    bars = _series(
        high="101",
        overrides={100: {"close": "120", "high": "120"}, -1: {"close": "115"}},
    )
    outcome = _high52(_input("000001", bars))
    assert outcome.stage == "near"
    assert outcome.values is not None
    assert outcome.values["days_since_high"] == N - 1 - 100


def test_high52_near_boundary_is_inclusive_at_minus_five_percent() -> None:
    at = _series(overrides={50: {"high": "200"}, -1: {"close": "190"}})
    below = _series(overrides={50: {"high": "200"}, -1: {"close": "189.9"}})
    assert _high52(_input("000001", at)).stage == "near"
    assert _high52(_input("000001", below)).stage is None


def test_high52_breakout_needs_the_high_within_three_sessions_and_three_percent() -> (
    None
):
    # The third most recent session is inside the breakout window.
    recent = _series(overrides={-3: {"high": "200"}, -1: {"close": "198"}})
    assert _high52(_input("000001", recent)).stage == "breakout"
    # The fourth most recent session is outside the breakout window.
    older = _series(overrides={-4: {"high": "200"}, -1: {"close": "198"}})
    assert _high52(_input("000001", older)).stage == "near"
    # fresh high but close 4% below it: near, not a breakout.
    deep = _series(overrides={-1: {"close": "192", "high": "200"}})
    assert _high52(_input("000001", deep)).stage == "near"


def test_high52_none_when_far_below_the_high() -> None:
    bars = _series(overrides={50: {"high": "300"}})
    outcome = _high52(_input("000001", bars))
    assert outcome.reason is None
    assert outcome.stage is None


def test_high52_days_since_high_counts_from_the_latest_equal_high() -> None:
    bars = _series(
        overrides={50: {"high": "200"}, -2: {"high": "200"}, -1: {"close": "198"}}
    )
    outcome = _high52(_input("000001", bars))
    assert outcome.values is not None
    assert outcome.values["days_since_high"] == 1
    assert outcome.stage == "near"


def test_high52_can_judge_exactly_200_sessions() -> None:
    bars = _series(count=200, overrides={-1: {"high": "103", "close": "103"}})
    result = _high52(_input("000001", bars))
    assert result.stage == "breakout"
    assert result.values is not None
    assert result.values["window_sessions"] == 200
    short = _series(count=199)
    assert _high52(_input("000001", short)).reason == "insufficient_history"


@pytest.mark.parametrize(
    ("build", "kwargs", "reason"),
    [
        (lambda: _series(count=100), {}, "insufficient_history"),
        (
            lambda: {d: b for d, b in _series().items() if d != _sessions()[-1]},
            {},
            "missing_session_bar",
        ),
        (
            lambda: {d: b for d, b in _series().items() if d != _sessions()[120]},
            {},
            "missing_session_bar",
        ),
        (lambda: _series(unsettled=[-1]), {}, "unsettled_bar"),
        (lambda: _series(unsettled=[40]), {}, "unsettled_bar"),
        (
            lambda: _series(overrides={30: {"close": "0", "high": "0", "low": "0"}}),
            {},
            "invalid_bar",
        ),
        (
            lambda: _series(
                overrides={
                    -1: {"volume": "0"},
                    -2: {"volume": "0"},
                    -3: {"volume": "0"},
                }
            ),
            {},
            "halted_suspect",
        ),
    ],
)
def test_high52_undeterminable_reasons(build, kwargs, reason) -> None:
    outcome = _high52(_input("000001", build(), **kwargs))
    assert outcome.reason == reason
    assert outcome.stage is None
    assert outcome.values is None


def test_a_symbol_without_the_session_bar_is_suspended_or_delisted_or_missing() -> None:
    days = _sessions()
    without = {d: b for d, b in _series().items() if d != days[-1]}
    assert _high52(_input("000001", without, suspended=True)).reason == (
        "trading_suspended"
    )
    assert _high52(_input("000001", without, delisted=True)).reason == "delisted"
    assert _high52(_input("000001", without)).reason == "missing_session_bar"
    for signal_eval in (_vol, _high52):
        assert signal_eval(_input("000001", {}, suspended=True)).reason == (
            "trading_suspended"
        )


def test_every_undeterminable_reason_is_in_the_closed_list() -> None:
    produced = {
        "insufficient_history",
        "missing_session_bar",
        "unsettled_bar",
        "official_close_conflict",
        "invalid_bar",
        "halted_suspect",
        "trading_suspended",
        "delisted",
        "no_volume",
    }
    assert produced == set(UNDETERMINABLE_REASONS)


# --- vol ---------------------------------------------------------------------


def test_vol_surge_at_exactly_one_point_eight_times_the_prior_average() -> None:
    bars = _series(
        high="101", overrides={-1: {"volume": "1800", "close": "90", "high": "101"}}
    )
    outcome = _vol(_input("000001", bars))
    assert outcome.stage == "surge"
    assert outcome.values is not None
    assert outcome.values["ratio"] == "1.8000"
    assert outcome.values["near_high"] is False


def test_vol_just_below_the_threshold_is_not_a_signal() -> None:
    bars = _series(overrides={-1: {"volume": "1799"}})
    outcome = _vol(_input("000001", bars))
    assert outcome.reason is None
    assert outcome.stage is None


def test_vol_breakout_requires_new_high_and_close_within_two_percent() -> None:
    at_limit = _series(
        high="101", overrides={-1: {"volume": "3000", "close": "102.9", "high": "105"}}
    )
    below_limit = _series(
        high="101", overrides={-1: {"volume": "3000", "close": "102.8", "high": "105"}}
    )
    equal_high = _series(high="101", overrides={-1: {"volume": "3000"}})
    assert _vol(_input("000001", at_limit)).stage == "breakout"
    assert _vol(_input("000001", below_limit)).stage == "surge"
    assert _vol(_input("000001", equal_high)).stage == "surge"


def test_vol_baseline_excludes_the_signal_session() -> None:
    # A huge signal-day volume must not lift its own baseline.
    bars = _series(overrides={-1: {"volume": "100000"}})
    outcome = _vol(_input("000001", bars))
    assert outcome.values is not None
    assert outcome.values["avg_volume"] == "1000.00"


@pytest.mark.parametrize(
    "overrides",
    [
        {-1: {"volume": "0"}},
        {
            -2: {"volume": "0"},
            -3: {"volume": "0"},
            -4: {"volume": "0"},
            -5: {"volume": "0"},
            -6: {"volume": "0"},
            -7: {"volume": "0"},
            -8: {"volume": "0"},
            -9: {"volume": "0"},
            -10: {"volume": "0"},
            -11: {"volume": "0"},
            -12: {"volume": "0"},
            -13: {"volume": "0"},
            -14: {"volume": "0"},
            -15: {"volume": "0"},
            -16: {"volume": "0"},
            -17: {"volume": "0"},
            -18: {"volume": "0"},
            -19: {"volume": "0"},
            -20: {"volume": "0"},
            -21: {"volume": "0"},
        },
    ],
)
def test_vol_no_volume_when_today_or_the_baseline_has_no_volume(overrides) -> None:
    outcome = _vol(_input("000001", _series(overrides=overrides)))
    assert outcome.reason == "no_volume"


def test_short_volume_definition_requires_enough_bars_for_halt_check() -> None:
    definition = replace(
        V1[VOL],
        params={**V1[VOL].params, "baseline_sessions": 3, "near_high_sessions": 3},
    )
    assert (
        _vol(_input("000001", _series(count=4)), definition).reason
        == "insufficient_history"
    )
    assert _vol(_input("000001", _series(count=5)), definition).reason is None


def test_vol_halted_symbols_are_not_judged() -> None:
    bars = _series(
        overrides={-1: {"volume": "0"}, -2: {"volume": "0"}, -3: {"volume": "0"}}
    )
    assert _vol(_input("000001", bars)).reason == "halted_suspect"


# --- rs ----------------------------------------------------------------------


def _rs_input(symbol: str, last_return: str) -> SymbolInput:
    bars = _series(overrides={-1: {"close": str(D(100) * (1 + D(last_return)))}})
    return _input(symbol, bars)


def test_rs_blend_is_the_weighted_sum_of_the_four_horizon_returns() -> None:
    bars = _series(overrides={-1: {"close": "150"}})
    anchor = max(
        day
        for day in _sessions()
        if day <= rules.rs_anchor_dates(_sessions()[-1], [3])[0]
    )
    bars[anchor] = replace(bars[anchor], close=D("125"), high=D("126"))
    inp = _input("000001", bars)
    outcome = rules.evaluate_rs_blend(inp, _sessions(), V1[RS])
    assert outcome.reason is None
    assert outcome.blend == D("1.9")  # 2 × 0.2 + 3 × 0.5
    assert outcome.values is not None
    assert set(outcome.values["returns"]) == {"3", "6", "9", "12"}


def test_rs_needs_the_deepest_anchor() -> None:
    short = _input("000001", _series(count=200))
    outcome = rules.evaluate_rs_blend(short, _sessions(N)[-200:], V1[RS])
    assert outcome.reason == "insufficient_history"


@pytest.mark.parametrize(
    ("unsettled", "reason"),
    [(False, "missing_session_bar"), (True, "unsettled_bar")],
)
def test_rs_halt_evidence_requires_contiguous_settled_sessions(unsettled, reason):
    days = _sessions()
    bars = _series(
        overrides={-4: {"volume": "0"}, -3: {"volume": "0"}, -1: {"volume": "0"}}
    )
    if unsettled:
        bars[days[-2]] = replace(bars[days[-2]], volume=D(0), settled=False)
    else:
        del bars[days[-2]]
    outcome = rules.evaluate_rs_blend(_input("000001", bars), days, V1[RS])
    assert outcome.reason == reason


def test_percentiles_are_mid_ranks_clamped_to_one_through_ninety_nine() -> None:
    four = rules.assign_percentiles({"a": D(1), "b": D(2), "c": D(3), "d": D(4)})
    assert four == {"a": 13, "b": 38, "c": 63, "d": 88}
    tied = rules.assign_percentiles({"a": D(1), "b": D(1), "c": D(2)})
    assert tied["a"] == tied["b"] == 33
    assert tied["c"] == 83
    assert rules.assign_percentiles({"a": D(1)}) == {"a": 50}
    many = {f"s{i:04d}": D(i) for i in range(1000)}
    ranked = rules.assign_percentiles(many)
    assert ranked["s0000"] == 1
    assert ranked["s0999"] == 99
    assert rules.assign_percentiles({}) == {}


def test_rs_leader_is_percentile_ninety_or_more() -> None:
    universe = [_rs_input(f"{i:06d}", str(D(i) / D(100))) for i in range(1, 21)]
    result = rules.compute_session(universe, _sessions(), V1)
    leaders = [e for e in result.events if e.signal == RS]
    # 20 symbols: mid-rank percentile of the top one is 97.5 -> 98, next 92.5 -> 93,
    # the third 87.5 -> 88 (below 90).
    assert [e.symbol for e in leaders] == ["000019", "000020"]
    assert [e.values["percentile"] for e in leaders] == [93, 98]
    assert all(e.stage == "leader" for e in leaders)
    assert leaders[0].values["universe"] == 20


# --- whole-session behaviour -------------------------------------------------


def test_every_symbol_is_checked_or_undeterminable_for_every_signal() -> None:
    days = _sessions()
    ok = _input(
        "000001",
        _series(overrides={-1: {"close": "110", "high": "111", "volume": "5000"}}),
    )
    short = _input("000002", _series(count=60))
    halted = _input(
        "000003",
        _series(
            overrides={-1: {"volume": "0"}, -2: {"volume": "0"}, -3: {"volume": "0"}}
        ),
    )
    gap = _input("000004", {d: b for d, b in _series().items() if d != days[-1]})
    result = rules.compute_session([ok, short, halted, gap], days, V1)
    assert result.counts["universe"] == 4
    for signal in SIGNALS:
        block = result.counts[signal]
        undetermined = sum(block["undeterminable"].values())
        assert block["checked"] + undetermined == 4
        listed = sum(len(s) for s in result.undeterminable[signal].values())
        assert listed == undetermined
    assert result.counts[HIGH52]["undeterminable"] == {
        "insufficient_history": 1,
        "halted_suspect": 1,
        "missing_session_bar": 1,
    }
    assert result.undeterminable[HIGH52]["halted_suspect"] == ["000003"]
    # The undeterminable symbols produce no event for any signal.
    assert {e.symbol for e in result.events} <= {"000001"}


def test_counts_report_every_known_stage_even_when_zero() -> None:
    quiet = _series(overrides={50: {"high": "300"}})  # far below its 52-week high
    result = rules.compute_session([_input("000001", quiet)], _sessions(), V1)
    for signal in SIGNALS:
        assert set(result.counts[signal]["signaled"]) == set(STAGES[signal])
        assert all(n == 0 for n in result.counts[signal]["signaled"].values())


def test_input_times_are_the_latest_window_ingest_and_the_signal_session_receipt() -> (
    None
):
    bars = _series()
    days = _sessions()
    old = datetime(2026, 1, 1, tzinfo=KST)
    late = datetime(2026, 1, 5, 7, 10, tzinfo=KST)
    newest = datetime(2026, 1, 6, 9, 0, tzinfo=KST)
    bars[days[50]] = rules.Bar(**{**bars[days[50]].__dict__, "ingested_at": newest})
    bars[days[-1]] = replace(bars[days[-1]], ingested_at=late, received_at=old)
    later_unsettled = replace(
        bars[days[-1]], ingested_at=newest + timedelta(days=1), settled=False
    )
    result = rules.compute_session(
        [_input("000001", bars), _input("000002", {days[-1]: later_unsettled})],
        days,
        V1,
    )
    assert result.input_basis_at == newest
    assert result.last_good_receipt_at == old
    assert old < late


# --- a definition change is a new version; old results stay readable ----------


def test_a_changed_definition_leaves_the_old_versions_results_unchanged() -> None:
    bars = _series(
        high="101",
        overrides={100: {"close": "120", "high": "120"}, -1: {"close": "115"}},
    )
    universe = [_input("000001", bars)]
    v1 = rules.compute_session(universe, _sessions(), V1)

    params = deepcopy(V1[HIGH52].params)
    params["near_pct"] = "0.02"  # a tighter v2
    v2_definition = Definition(
        name=HIGH52,
        version="v2",
        params=params,
        inference={"note": "synthetic"},
    )
    assert v2_definition.params_sha256 != V1[HIGH52].params_sha256
    changed = {**V1, HIGH52: v2_definition}
    v2 = rules.compute_session(universe, _sessions(), changed)

    v1_high = [e for e in v1.events if e.signal == HIGH52]
    v2_high = [e for e in v2.events if e.signal == HIGH52]
    assert [e.stage for e in v1_high] == ["near"]
    assert v2_high == []  # the same data no longer qualifies under v2
    # Re-running the v1 definition afterwards gives the identical v1 result.
    assert rules.compute_session(universe, _sessions(), V1).events == v1.events
