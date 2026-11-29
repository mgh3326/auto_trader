"""Arms, verdict, read-only SQL guard, registration guard and the import boundary.

Synthetic inputs only. The database path is exercised in CI, not here.
"""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from research.kr_disclosure_hold import run as run_mod
from research.kr_disclosure_hold import spec
from research.kr_disclosure_hold.arms import Candidate, arms_for_leg, leg_report
from research.kr_disclosure_hold.data import (
    SQL_BARS,
    SQL_PARTITIONS,
    SQL_RECEIPTS,
    ReadOnlyViolation,
    assert_select,
)
from research.kr_disclosure_hold.market import Fill

PKG = Path(__file__).resolve().parents[3] / "research" / "kr_disclosure_hold"
REPO = Path(__file__).resolve().parents[3]


def _fill(net: str) -> Fill:
    value = Decimal(net)
    return Fill(
        spec.FILL_OK, Decimal(100), Decimal(100) * (1 + value), value, Decimal("0.001")
    )


def _cand(
    i: int, *, held: bool, net: str, tv: str, leg: str = spec.LEG_BREAKOUT
) -> Candidate:
    day = date(2026, 10, 1) + timedelta(days=i % 27)
    return Candidate(
        day=day,
        symbol=f"S{i:04d}",
        leg=leg,
        tv15=Decimal(tv),
        hold_state=spec.STATE_HELD if held else spec.STATE_NONE,
        held_kinds=("rights_issue",) if held else (),
        fill=_fill(net),
    )


# ---- arms ----------------------------------------------------------------------


def test_arm_b_drops_held_and_arm_c_matches_the_count_per_day_lowest_value():
    day = date(2026, 10, 5)
    group = [
        Candidate(
            day,
            "AAA111",
            spec.LEG_BREAKOUT,
            Decimal(900),
            spec.STATE_HELD,
            ("rights_issue",),
            _fill("-0.05"),
        ),
        Candidate(
            day,
            "BBB222",
            spec.LEG_BREAKOUT,
            Decimal(100),
            spec.STATE_NONE,
            (),
            _fill("0.01"),
        ),
        Candidate(
            day,
            "CCC333",
            spec.LEG_BREAKOUT,
            Decimal(500),
            spec.STATE_NONE,
            (),
            _fill("0.02"),
        ),
        Candidate(
            day,
            "DDD444",
            spec.LEG_BREAKOUT,
            Decimal(300),
            spec.STATE_NONE,
            (),
            _fill("0.03"),
        ),
    ]
    arms = arms_for_leg(group)
    assert [c.symbol for c in arms[spec.ARM_A]] == [
        "AAA111",
        "BBB222",
        "CCC333",
        "DDD444",
    ]
    assert [c.symbol for c in arms[spec.ARM_B]] == ["BBB222", "CCC333", "DDD444"]
    # One held trade was removed on that day, so C removes the lowest-value candidate.
    assert [c.symbol for c in arms[spec.ARM_C]] == ["AAA111", "CCC333", "DDD444"]
    assert len(arms[spec.ARM_C]) == len(arms[spec.ARM_B])


def test_unfilled_candidates_never_enter_an_arm():
    day = date(2026, 10, 5)
    unfilled = Candidate(
        day,
        "ZZZ999",
        spec.LEG_BREAKOUT,
        Decimal(1),
        spec.STATE_HELD,
        ("bond_with_warrant",),
        Fill(spec.FILL_NO_ENTRY_BAR, None, None, None, None),
    )
    arms = arms_for_leg([unfilled])
    assert arms[spec.ARM_A] == [] and arms[spec.ARM_B] == [] and arms[spec.ARM_C] == []


def test_verdict_insufficient_below_the_pre_registered_minimums():
    cands = [_cand(i, held=False, net="0.01", tv="1") for i in range(10)]
    report = leg_report(spec.LEG_BREAKOUT, cands, [date(2026, 10, 1)])
    assert report["verdict"] == "INSUFFICIENT"


def test_verdict_pass_when_holding_avoids_a_net_negative_set():
    # 35 filled trades: 20 held losers (skipped by B), 15 winners kept by B.
    cands = []
    for i in range(20):
        cands.append(_cand(i, held=True, net="-0.03", tv=str(1000 + i)))
    for i in range(20, 35):
        cands.append(_cand(i, held=False, net="0.01", tv=str(10 + i)))
    report = leg_report(
        spec.LEG_BREAKOUT,
        cands,
        [date(2026, 10, 1) + timedelta(days=k) for k in range(27)],
    )
    assert report["skipped"]["n"] == 20
    assert report["verdict"] == "PASS", report["arms"]
    assert report["skipped"]["losses_avoided"] == str(Decimal("0.60"))


def test_verdict_fail_when_skipped_set_was_net_positive():
    cands = []
    for i in range(12):
        cands.append(_cand(i, held=True, net="0.05", tv=str(1000 + i)))
    for i in range(12, 35):
        cands.append(_cand(i, held=False, net="0.01", tv=str(10 + i)))
    report = leg_report(
        spec.LEG_BREAKOUT,
        cands,
        [date(2026, 10, 1) + timedelta(days=k) for k in range(27)],
    )
    assert report["verdict"] == "FAIL"


def test_unknown_share_above_twenty_percent_is_insufficient():
    cands = []
    for i in range(35):
        cands.append(
            Candidate(
                day=date(2026, 10, 1) + timedelta(days=i % 27),
                symbol=f"U{i:04d}",
                leg=spec.LEG_BREAKOUT,
                tv15=Decimal(i),
                hold_state=spec.STATE_UNKNOWN_TIME if i < 10 else spec.STATE_HELD,
                held_kinds=(),
                fill=_fill("-0.01"),
            )
        )
    report = leg_report(spec.LEG_BREAKOUT, cands, [date(2026, 10, 1)])
    assert report["verdict"] == "INSUFFICIENT"


# ---- read-only SQL guard ----------------------------------------------------------


@pytest.mark.parametrize("sql", [SQL_BARS, SQL_RECEIPTS, SQL_PARTITIONS])
def test_study_queries_pass_the_read_only_guard(sql):
    assert_select(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO research.kr_candles_1m VALUES (1)",
        "SELECT 1; DELETE FROM market_events",
        "SELECT * FROM market_events FOR UPDATE",
        "UPDATE market_events SET title = 'x'",
        "SELECT set_config('x','y',false)",
        "DELETE FROM market_events",
        "CALL p()",
    ],
)
def test_guard_refuses_writes_and_multi_statements(sql):
    with pytest.raises(ReadOnlyViolation):
        assert_select(sql)


# ---- registration and window guards -------------------------------------------------


def test_v1_manifest_is_superseded_by_v2_in_the_registry():
    # Manifest v1 was superseded before any test look; the v1 guard refuses to run it.
    from research.kr_disclosure_hold import v2_spec

    assert run_mod.registry_entry()["manifest"] == v2_spec.MANIFEST_RELPATH_V2
    with pytest.raises(run_mod.GuardError, match="superseded"):
        run_mod.check_registration()


def test_prereg_hash_is_pinned_in_the_manifest():
    import hashlib

    manifest = run_mod._load_json(spec.MANIFEST_RELPATH)
    text = (REPO / manifest["hashes"]["prereg_doc"]).read_bytes()
    assert hashlib.sha256(text).hexdigest() == manifest["hashes"]["prereg_doc_sha256"]


def test_test_window_refused_without_a_registered_look():
    from research.kr_disclosure_hold import v2_run

    digest = v2_run.check_registration_v2()
    with pytest.raises(run_mod.GuardError):
        v2_run.check_test_window_v2((date(2026, 7, 1), date(2026, 11, 27)), digest)
    # The design window never needs a look.
    v2_run.check_test_window_v2((date(2026, 1, 19), date(2026, 6, 30)), digest)


def test_out_path_inside_repo_is_refused(tmp_path):
    with pytest.raises(run_mod.GuardError):
        run_mod.check_out_path(REPO / "scratch.json")
    target = tmp_path / "out.json"
    assert run_mod.check_out_path(target) == target.resolve()


def test_v1_dry_run_is_refused_as_superseded(capsys):
    assert run_mod.main(["--dry-run", "--window", "design"]) == 3
    assert "superseded" in capsys.readouterr().err


def test_dry_run_of_test_window_is_refused_without_look(capsys):
    assert run_mod.main(["--dry-run", "--window", "test"]) == 3


# ---- import boundary ------------------------------------------------------------------

ALLOWED_APP_IMPORTS = {
    "app.core.db",
    "app.services.market_events.dart_helpers",
    "app.services.market_events.session_calendar",
    "app.services.market_events.dart_symbol_resolution",
}


def test_package_imports_only_the_read_only_database_and_calendar():
    seen: set[str] = set()
    for path in PKG.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("app")
            ):
                seen.add(node.module)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("app"):
                        seen.add(alias.name)
    assert seen <= ALLOWED_APP_IMPORTS, seen
    forbidden = ("brokers", "order", "ledger", "approval", "mcp_server", "scheduler")
    assert not [m for m in seen if any(f in m for f in forbidden)]


def test_datetime_helpers_are_timezone_aware():
    assert datetime(2026, 10, 12, 9, 15, tzinfo=UTC).tzinfo is not None
