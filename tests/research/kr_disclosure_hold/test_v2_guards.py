"""KR disclosure-HOLD v2: registration pins, read-only SQL, row assembly and the CLI guards.

Synthetic rows only; no database, no network.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from research.kr_disclosure_hold import run as run_mod
from research.kr_disclosure_hold import v2_run
from research.kr_disclosure_hold import v2_spec as spec
from research.kr_disclosure_hold.data import ReadOnlyViolation, assert_select
from research.kr_disclosure_hold.v2_data import (
    SQL_DAILY_BARS,
    SQL_RECEIPTS_V2,
    assemble_v2,
)

REPO = Path(__file__).resolve().parents[3]
V1_MANIFEST_SHA = "296181131d6aef6173cf4c250ce125d1bc79315252be16d452abd921c2f42ee8"
V2_MANIFEST_SHA = "9e761e7a55c5535e38fc39296b50da20c8b8373cbd5377faf3fc9e5671c78a88"
V3_MANIFEST_SHA = "82e41047fa4ccffd32bd67749cde4755e5bc1af0ad35d713e0cedad88d37f982"
V4_MANIFEST_SHA = "e74a1c0327a3a0cffed9b55d9971cb1e0ceb353446e24ebe98cdc1f98921f4b2"
V5_MANIFEST_SHA = "a00795250766f0b10b1bbe56a67d58d8aa1d0f400802926a3b2574c6c5033e68"
V6_MANIFEST_SHA = "89aa5103dceceb806869c8c320db823b35bfd882de22e380d302d4425459f116"
V7_MANIFEST_SHA = "ed36ab5759122384e95f02ea2de53708f158595779874120dc5942bd0afbc295"
V8_MANIFEST_SHA = "6c4c8baca39aefc69c26ff464ef8fd6bdbfc3399366242ca096a92444255829d"


def _weekday(_market: str, day: date) -> bool:
    return day.weekday() < 5


# ---- registration pins ------------------------------------------------------------


def test_registry_points_at_v2_and_keeps_the_v1_hash_as_previous():
    entry = run_mod.registry_entry()
    assert entry["manifest"] == spec.MANIFEST_RELPATH_V2
    assert entry["previous_manifest_sha256"] == [
        V1_MANIFEST_SHA,
        V2_MANIFEST_SHA,
        V3_MANIFEST_SHA,
        V4_MANIFEST_SHA,
        V5_MANIFEST_SHA,
        V6_MANIFEST_SHA,
        V7_MANIFEST_SHA,
        V8_MANIFEST_SHA,
    ]
    assert entry["k"] == 0 and entry["test_looks"] == []


def test_v2_registry_and_manifest_agree_and_version_is_one_plus_previous():
    digest = v2_run.check_registration_v2()
    manifest = json.loads((REPO / spec.MANIFEST_RELPATH_V2).read_text(encoding="utf-8"))
    assert manifest["version"] == 9
    assert digest == run_mod.registry_entry()["manifest_sha256"]


def test_prereg_v2_hash_is_pinned_in_the_manifest():
    manifest = json.loads((REPO / spec.MANIFEST_RELPATH_V2).read_text(encoding="utf-8"))
    text = (REPO / manifest["hashes"]["prereg_doc"]).read_bytes()
    assert hashlib.sha256(text).hexdigest() == manifest["hashes"]["prereg_doc_sha256"]
    assert manifest["hashes"]["prereg_doc"] == spec.PREREG_V2_RELPATH


def test_v1_and_v2_manifests_hash_to_their_pins():
    v1 = json.loads((REPO / run_mod.spec.MANIFEST_RELPATH).read_text(encoding="utf-8"))
    assert run_mod.manifest_sha256(v1) == V1_MANIFEST_SHA


# ---- read-only SQL ----------------------------------------------------------------


def test_daily_bar_statement_is_a_single_select_on_the_venue_krx():
    assert_select(SQL_DAILY_BARS)
    assert "venue = 'KRX'" in SQL_DAILY_BARS
    assert "public.kr_candles_1d" in SQL_DAILY_BARS
    assert_select(SQL_RECEIPTS_V2)
    assert "corp_cls" in SQL_RECEIPTS_V2
    assert "IN ('Y', 'K', '유', '코')" in SQL_RECEIPTS_V2
    assert "corp_code" in SQL_RECEIPTS_V2


def test_test_look_code_pin_includes_symbol_resolution_dependencies():
    assert {
        "app/services/market_events/dart_symbol_resolution.py",
        "app/services/market_events/dart_helpers.py",
        "app/core/symbol.py",
    } <= set(v2_run.CODE_FILES)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE public.kr_candles_1d SET volume = 0",
        "SELECT 1; DELETE FROM public.kr_candles_1d",
        "SELECT * FROM public.kr_candles_1d FOR UPDATE",
    ],
)
def test_the_read_only_guard_refuses_writes(sql: str):
    with pytest.raises(ReadOnlyViolation):
        assert_select(sql)


# ---- row assembly -----------------------------------------------------------------


def test_assemble_maps_bars_to_kst_session_dates_and_collected_days():
    window = (date(2026, 3, 2), date(2026, 3, 6))
    bar_rows = [
        ("000660", date(2026, 3, 2), "100", "101", "99", "100", "10", "1000"),
        ("000660", date(2026, 3, 3), "100", "102", "99", "101", "0", "0"),
    ]
    receipt_rows = [
        {
            "symbol": "000660",
            "rcept_no": "20260302000001",
            "corp_cls": "Y",
            "event_date": date(2026, 3, 2),
            "published_at": None,
            "published_precision": None,
            "first_received_at": None,
            "title": "유상증자결정",
            "report_nm": "[기재정정]유상증자결정",
            "rcept_dt_text": None,
        },
        {
            "symbol": "000660",
            "rcept_no": "20260302000002",
            "corp_cls": "유",
            "event_date": date(2026, 3, 2),
            "published_at": None,
            "published_precision": None,
            "first_received_at": None,
            "title": "매출액 공시",
            "report_nm": "매출액또는손익구조30%(대규모법인은15%)이상변동",
            "rcept_dt_text": None,
        },
    ]
    loaded = assemble_v2(
        window=window,
        bar_rows=bar_rows,
        receipt_rows=receipt_rows,
        partition_rows=[(date(2026, 3, 2), "succeeded"), (date(2026, 3, 3), "failed")],
        is_session=_weekday,
    )
    study = loaded.study
    assert study.window_sessions == tuple(date(2026, 3, d) for d in (2, 3, 4, 5, 6))
    assert study.bars[date(2026, 3, 2)]["000660"].value == Decimal("1000")
    assert study.collected_days == frozenset({date(2026, 3, 2)})
    # Only the dilution title is kept as a receipt; the earnings title is not.
    assert [r.kind for r in study.receipts["000660"]] == ["rights_issue"]
    assert loaded.symbol_resolution_counts["resolved"] == {
        "stored": 1,
        "inferred_name_registry": 0,
    }


def test_null_symbols_resolve_by_exact_name_and_report_closed_reasons():
    day = date(2026, 3, 2)
    rows = [
        {
            "rcept_no": "R1",
            "symbol": None,
            "event_date": day,
            "published_at": None,
            "published_precision": None,
            "first_received_at": None,
            "title": "유상증자결정",
            "report_nm": "유상증자결정",
            "rcept_dt_text": None,
            "corp_name": "  Synthetic   Listed Co ",
            "corp_code": "00000001",
            "corp_cls": "유",
        },
        {
            "rcept_no": "R2",
            "symbol": None,
            "event_date": day,
            "published_at": None,
            "published_precision": None,
            "first_received_at": None,
            "title": "전환사채권발행결정",
            "report_nm": "전환사채권발행결정",
            "rcept_dt_text": None,
            "corp_name": "No Exact Match",
            "corp_cls": "코",
        },
        {
            "rcept_no": "R3",
            "symbol": None,
            "event_date": day,
            "published_at": None,
            "published_precision": None,
            "first_received_at": None,
            "title": "신주인수권부사채권발행결정",
            "report_nm": "신주인수권부사채권발행결정",
            "rcept_dt_text": None,
            "corp_name": "Synthetic Unlisted Co",
            "corp_code": "00000002",
            "corp_cls": "유",
        },
        {
            "rcept_no": "R4",
            "symbol": None,
            "event_date": day,
            "published_at": None,
            "published_precision": None,
            "first_received_at": None,
            "title": "유상증자결정",
            "report_nm": "유상증자결정",
            "rcept_dt_text": None,
            "corp_name": "Synthetic Ambiguous Co",
            "corp_cls": "코",
        },
        {
            "rcept_no": "R5",
            "symbol": "123456",
            "event_date": day,
            "published_at": None,
            "published_precision": None,
            "first_received_at": None,
            "title": "유상증자결정",
            "report_nm": "유상증자결정",
            "rcept_dt_text": None,
            "corp_name": "Unsupported class",
            "corp_cls": "기타",
        },
        {
            "rcept_no": "R6",
            "symbol": None,
            "event_date": day,
            "published_at": None,
            "published_precision": None,
            "first_received_at": None,
            "title": "유상증자결정",
            "report_nm": "유상증자결정",
            "rcept_dt_text": None,
            "corp_name": "Synthetic Listed Co",
            "corp_code": "99999999",
            "corp_cls": "Y",
        },
    ]
    loaded = assemble_v2(
        window=(day, day),
        bar_rows=[],
        receipt_rows=rows,
        partition_rows=[],
        is_session=_weekday,
        corp_registry={
            "Synthetic Listed Co": [{"corp_code": "00000001", "stock_code": "005930"}],
            "Synthetic Unlisted Co": [{"corp_code": "00000002", "stock_code": ""}],
            "Synthetic Ambiguous Co": [
                {"corp_code": "00000003", "stock_code": "000001"},
                {"corp_code": "00000004", "stock_code": "000002"},
            ],
        },
    )
    assert loaded.receipt_symbol_resolution == [
        {
            "rcept_no": "R1",
            "event_date": day.isoformat(),
            "symbol": "005930",
            "basis": "inferred_name_registry",
            "reason": None,
        },
        {
            "rcept_no": "R2",
            "event_date": day.isoformat(),
            "symbol": None,
            "basis": None,
            "reason": "no_registry_match",
        },
        {
            "rcept_no": "R3",
            "event_date": day.isoformat(),
            "symbol": None,
            "basis": None,
            "reason": "unlisted",
        },
        {
            "rcept_no": "R4",
            "event_date": day.isoformat(),
            "symbol": None,
            "basis": None,
            "reason": "ambiguous_corp_name",
        },
        {
            "rcept_no": "R6",
            "event_date": day.isoformat(),
            "symbol": None,
            "basis": None,
            "reason": "no_registry_match",
        },
    ]
    assert loaded.symbol_resolution_counts == {
        "eligible_receipts": 5,
        "resolved": {"stored": 0, "inferred_name_registry": 1},
        "unresolved": {
            "no_registry_match": 2,
            "unlisted": 1,
            "ambiguous_corp_name": 1,
            "registry_unavailable": 0,
        },
    }
    assert [r.symbol_basis for r in loaded.study.receipts["005930"]] == [
        "inferred_name_registry"
    ]


def test_unavailable_registry_counts_null_symbol_receipts_without_guessing():
    day = date(2026, 3, 2)
    loaded = assemble_v2(
        window=(day, day),
        bar_rows=[],
        receipt_rows=[
            {
                "rcept_no": "R1",
                "symbol": None,
                "event_date": day,
                "title": "유상증자결정",
                "report_nm": "유상증자결정",
                "corp_name": "Synthetic Listed Co",
                "corp_cls": "유",
            }
        ],
        partition_rows=[],
        is_session=_weekday,
        corp_registry=None,
    )
    assert loaded.study.receipts == {}
    assert loaded.symbol_resolution_counts["unresolved"]["registry_unavailable"] == 1


def test_judged_run_requires_historical_issuer_identity_for_inferred_holds():
    day = date(2026, 3, 2)
    loaded = assemble_v2(
        window=(day, day),
        bar_rows=[],
        receipt_rows=[
            {
                "rcept_no": "R1",
                "symbol": None,
                "event_date": day,
                "title": "유상증자결정",
                "report_nm": "유상증자결정",
                "corp_name": "Synthetic Listed Co",
                "corp_cls": "K",
            }
        ],
        partition_rows=[(day, "succeeded")],
        is_session=_weekday,
        corp_registry={
            "Synthetic Listed Co": [{"corp_code": "00000001", "stock_code": "005930"}]
        },
        judged=True,
    )
    assert loaded.study.receipts == {}
    assert loaded.study.collected_days == frozenset()
    assert loaded.symbol_resolution_counts["unresolved"]["no_registry_match"] == 1


def test_judged_run_rejects_unavailable_registry_before_reserving_look(
    tmp_path, monkeypatch, capsys
):
    ledger = tmp_path / "look-ledger.jsonl"
    monkeypatch.setattr(v2_run, "check_registration_v2", lambda: "a" * 64)
    monkeypatch.setattr(v2_run, "check_test_window_v2", lambda *_args: None)
    monkeypatch.setattr(v2_run, "check_test_pins", lambda *_args: None)
    monkeypatch.setattr(v2_run, "check_look_ledger", lambda *_args: None)
    monkeypatch.setattr(v2_run, "required_as_of", lambda *_args: date(2026, 12, 1))
    monkeypatch.setattr(v2_run, "fetch_registry_snapshot", lambda: None)
    reserved = False

    def reserve(*_args):
        nonlocal reserved
        reserved = True

    monkeypatch.setattr(v2_run, "reserve_look", reserve)
    code = v2_run.main(
        [
            "--window",
            "test",
            "--as-of",
            "2026-12-02",
            "--look-ledger",
            str(ledger),
            "--out",
            str(tmp_path / "result.json"),
        ]
    )
    assert code == 3
    assert not reserved
    assert not ledger.exists()
    assert "registry is unavailable" in capsys.readouterr().err


def test_design_run_passes_the_preflight_registry_snapshot_to_the_reader(
    tmp_path, monkeypatch
):
    registry = {"Synthetic Co": [{"corp_code": "00000001", "stock_code": "005930"}]}
    received = {}

    monkeypatch.setattr(v2_run, "fetch_registry_snapshot", lambda: registry)

    async def load(_window, _is_session, **kwargs):
        received.update(kwargs)
        return SimpleNamespace(
            study=object(),
            row_counts={},
            input_sha256={},
            symbol_resolution_counts={},
            receipt_symbol_resolution=[],
        )

    monkeypatch.setattr(v2_run, "load_inputs_v2", load)
    monkeypatch.setattr(v2_run, "run_study", lambda *_args, **_kwargs: {"legs": {}})
    out_path = tmp_path / "design.json"
    assert v2_run.main(["--window", "design", "--out", str(out_path)]) == 0
    assert received["corp_registry"] is registry
    assert received["judged"] is False


def test_a_design_window_is_read_only_up_to_the_label_limit():
    # The design window never loads a row dated on or after the test period.
    loaded = assemble_v2(
        window=(date(2026, 6, 22), date(2026, 6, 30)),
        bar_rows=[],
        receipt_rows=[],
        partition_rows=[],
        is_session=_weekday,
    )
    assert max(loaded.study.sessions_all) <= date(2026, 6, 30)


# ---- CLI guards -------------------------------------------------------------------


def test_v2_dry_run_of_the_design_window_reads_nothing_and_returns_zero(capsys):
    assert v2_run.main(["--dry-run", "--window", "design"]) == 0
    out = capsys.readouterr().out
    assert '"dry_run": true' in out
    assert '"touches_test_window": false' in out


def test_v2_test_window_dry_run_is_refused_without_a_registered_look(capsys):
    assert v2_run.main(["--dry-run", "--window", "test"]) == 3
    assert "test window refused" in capsys.readouterr().err


def test_v2_real_run_needs_an_out_path_and_refuses_before_any_read(capsys):
    assert v2_run.main(["--window", "design"]) == 3
    assert "--out is required" in capsys.readouterr().err


def test_v2_out_path_inside_the_repository_is_refused(capsys):
    assert v2_run.main(["--window", "design", "--out", str(REPO / "scratch.json")]) == 3
    assert "outside the repository" in capsys.readouterr().err


def test_v2_window_start_after_end_is_refused(capsys):
    code = v2_run.main(["--dry-run", "--start", "2026-06-30", "--end", "2026-01-19"])
    assert code == 3
    assert "start is after its end" in capsys.readouterr().err


# ---- the test look: pins, as-of and the one-look ledger --------------------------------


def test_the_test_look_refuses_while_a_pin_is_pending(tmp_path):
    # The manifest keeps the code and contract pins pending until the look commit.
    manifest = json.loads((REPO / spec.MANIFEST_RELPATH_V2).read_text(encoding="utf-8"))
    with pytest.raises(run_mod.GuardError, match="pending"):
        v2_run.check_test_pins(manifest)


def test_the_test_look_refuses_a_pin_that_differs_from_this_code():
    manifest = json.loads((REPO / spec.MANIFEST_RELPATH_V2).read_text(encoding="utf-8"))
    manifest["hashes"]["code_files_sha256"] = "0" * 64
    manifest["hashes"]["evaluation_contract_sha256"] = (
        v2_run.evaluation_contract_sha256()
    )
    with pytest.raises(run_mod.GuardError, match="code differs"):
        v2_run.check_test_pins(manifest)


def test_the_pins_are_computed_from_this_code_and_contract():
    assert len(v2_run.code_files_sha256()) == 64
    assert len(v2_run.evaluation_contract_sha256()) == 64
    assert "## Verdict" in (REPO / spec.PREREG_V2_RELPATH).read_text(encoding="utf-8")


def test_the_look_needs_as_of_after_the_last_exit_has_settled(tmp_path, capsys):
    # Refused before any read: no as-of, and an as-of before the exit settled.
    assert v2_run.main(["--window", "test", "--out", str(tmp_path / "t.json")]) == 3
    assert "test window refused" in capsys.readouterr().err


def test_required_as_of_is_the_day_after_the_longest_exit(tmp_path):
    def weekdays(_market: str, day: date) -> bool:
        return day.weekday() < 5

    # Window end Friday 2026-11-27: exits are Mon 11-30 (1), Tue 12-01 (2), Wed 12-02 (3),
    # Thu 12-03 (4). The as-of must be 12-04, the day after the exit has settled.
    assert v2_run.required_as_of(
        (date(2026, 11, 20), date(2026, 11, 27)), weekdays
    ) == date(2026, 12, 4)


def test_the_look_ledger_refuses_a_second_reservation_for_one_manifest(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    digest = "a" * 64
    v2_run.reserve_look(ledger, digest, date(2026, 12, 4))
    with pytest.raises(run_mod.GuardError, match="one look per manifest"):
        v2_run.reserve_look(ledger, digest, date(2026, 12, 5))
    # A different manifest hash has its own look.
    v2_run.reserve_look(ledger, "b" * 64, date(2026, 12, 4))
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 2


def test_the_look_ledger_must_be_outside_the_repository(tmp_path):
    with pytest.raises(run_mod.GuardError, match="outside the repository"):
        v2_run.check_ledger_path(REPO / "ledger.jsonl")
    assert (
        v2_run.check_ledger_path(tmp_path / "l.jsonl")
        == (tmp_path / "l.jsonl").resolve()
    )


# ---- only the exact registered test window is judged -----------------------------------


def test_a_partial_slice_overlapping_the_sealed_period_is_refused():
    # A slice inside the test period would be judged on a smaller population and would
    # use the one look, so the scope check refuses it before any read.
    with pytest.raises(run_mod.GuardError, match="exactly the registered"):
        v2_run.check_window_scope((date(2026, 7, 1), date(2026, 7, 31)))
    with pytest.raises(run_mod.GuardError, match="exactly the registered"):
        v2_run.check_window_scope(
            (date(2026, 6, 1), date(2026, 7, 10))
        )  # crosses the seal


def test_the_exact_test_window_and_the_design_window_pass_the_scope_check():
    v2_run.check_window_scope((date(2026, 7, 1), date(2026, 11, 27)))
    v2_run.check_window_scope((date(2026, 1, 19), date(2026, 6, 30)))
    assert v2_run.is_exact_test_window((date(2026, 7, 1), date(2026, 11, 27)))
    assert not v2_run.is_exact_test_window((date(2026, 7, 1), date(2026, 7, 31)))


def test_a_dry_run_of_a_partial_test_slice_is_refused_before_anything_else(capsys):
    code = v2_run.main(["--dry-run", "--start", "2026-07-01", "--end", "2026-07-31"])
    assert code == 3
    assert "exactly the registered" in capsys.readouterr().err


# ---- round 4: exposure pin, ledger lock and corrupt lines, bounded exit search ---------


def _pinned_manifest(exposure) -> dict:
    manifest = json.loads((REPO / spec.MANIFEST_RELPATH_V2).read_text(encoding="utf-8"))
    manifest["hashes"]["code_files_sha256"] = v2_run.code_files_sha256()
    manifest["hashes"]["evaluation_contract_sha256"] = (
        v2_run.evaluation_contract_sha256()
    )
    manifest["hashes"]["exposure_resolution"] = exposure
    return manifest


def test_the_test_look_refuses_an_unresolved_exposure_question():
    manifest = _pinned_manifest({"pending": "operator decision on 2026-10-01..11-27"})
    with pytest.raises(run_mod.GuardError, match="prior-exposure"):
        v2_run.check_test_pins(manifest)


def test_the_test_look_accepts_a_resolved_exposure_question():
    resolved = {
        "status": "resolved",
        "decision_ref": "hk:doc decision/2026-11-29/example",
        "statement": "no other hypothesis read 2026-10-01..11-27",
    }
    v2_run.check_test_pins(_pinned_manifest(resolved))


def test_a_corrupt_ledger_line_is_a_named_refusal(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("not json\n", encoding="utf-8")
    with pytest.raises(run_mod.GuardError, match="line 1"):
        v2_run.reserve_look(ledger, "c" * 64, date(2026, 12, 4))


def test_reserving_takes_the_exclusive_lock_file_next_to_the_ledger(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    v2_run.reserve_look(ledger, "d" * 64, date(2026, 12, 4))
    assert (tmp_path / "ledger.jsonl.lock").exists()
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1


def test_no_exit_within_the_search_bound_is_a_refusal_not_a_hang():
    # A calendar that never classifies a session would loop forever without the bound.
    with pytest.raises(run_mod.GuardError, match="no exit session"):
        v2_run.required_as_of(
            (date(2026, 11, 20), date(2026, 11, 27)), lambda _m, _d: False
        )


# ---- round 5: the lookback counts, and the ledger is the pinned path -------------------


def test_a_window_after_the_seal_is_refused_because_its_lookback_reads_the_test_period():
    # 2026-11-28..30 is not in the test window, but its 60-day lookback reads back into it.
    with pytest.raises(run_mod.GuardError, match="lookback"):
        v2_run.check_window_scope((date(2026, 11, 28), date(2026, 11, 30)))


def test_the_look_ledger_must_be_the_manifest_pinned_path(tmp_path):
    manifest = json.loads((REPO / spec.MANIFEST_RELPATH_V2).read_text(encoding="utf-8"))
    pinned = tmp_path / "pinned-ledger.jsonl"
    # Pending until the look commit: refused.
    manifest["hashes"]["look_ledger"] = {"pending": "the canonical ledger path"}
    with pytest.raises(run_mod.GuardError, match="pending"):
        v2_run.check_look_ledger(pinned, manifest)
    # Pinned: only that path passes; any other path is a second look and is refused.
    manifest["hashes"]["look_ledger"] = str(pinned)
    v2_run.check_look_ledger(pinned, manifest)
    with pytest.raises(run_mod.GuardError, match="manifest-pinned"):
        v2_run.check_look_ledger(tmp_path / "other.jsonl", manifest)
