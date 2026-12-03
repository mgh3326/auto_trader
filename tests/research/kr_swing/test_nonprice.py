import hashlib
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from research.kr_swing import nonprice
from research.kr_swing.nonprice import (
    KST,
    Evidence,
    Signal,
    attach,
    compare,
    direct_positive,
)
from scripts.ci.experiment_registry_lint import canonical_sha256

CAPTURE = datetime(2026, 12, 4, 21, tzinfo=KST)
BEFORE = CAPTURE - timedelta(seconds=1)
AFTER = CAPTURE + timedelta(seconds=1)


def toss(received, observed, ingested):
    values = vars(Evidence("toss_ai", received, "direct", 1)) | {
        "observed": observed,
        "ingested": ingested,
    }
    return SimpleNamespace(**values)


def test_join_requires_strict_receipt_and_same_day_collection_proof():
    signal = Signal(1, CAPTURE.date(), "A", CAPTURE)
    inputs = attach(
        signal,
        [
            Evidence("news", BEFORE, "industry", 1),
            Evidence("news", CAPTURE, "direct", 1),
            toss(AFTER, BEFORE, BEFORE),
            Evidence("dart", BEFORE - timedelta(days=1), "direct", 1),
        ],
        {"dart": BEFORE, "naver_disclosure": CAPTURE, "toss_ai": AFTER},
    )

    assert inputs["dart"].state == "confirmed_none"
    assert inputs["naver_disclosure"].state == "not_collected"
    assert inputs["toss_ai"].state == "not_collected"
    assert inputs["peer_strength"].state == "not_collected"
    assert inputs["news"].state == "present"
    assert len(inputs["news"].evidence) == 1
    assert not direct_positive(inputs)


def test_compare_matches_within_each_group_and_date_and_reports_stored_returns():
    signals, inputs, outcomes = [], {}, {}
    for group in ("A", "B"):
        for offset, count in enumerate((1, 2, 0)):
            capture = CAPTURE + timedelta(days=offset)
            for index in range(3):
                signal = Signal(len(signals), capture.date(), group, capture)
                signals.append(signal)
                inputs[signal.id] = attach(
                    signal,
                    [toss(*(capture - timedelta(seconds=1),) * 3)]
                    if index < count
                    else [],
                    {},
                )
                outcomes[signal.id] = [
                    SimpleNamespace(
                        kind="horizon",
                        horizon=20,
                        net_return=offset + index / 10,
                        fill_status="filled",
                    )
                ]
    result = compare(signals, inputs, outcomes)
    assert result == compare(list(reversed(signals)), inputs, outcomes)
    for data in result["groups"].values():
        assert data["price_only"]["signals"] == 9
        assert (
            data["direct_positive"]["signals"] == data["matched_count"]["signals"] == 3
        )
        assert data["direct_positive"]["horizons"][20]["mean"] == (0 + 1 + 1.1) / 3
        assert data["matched_count"]["horizons"][20]["median"] >= 1
        assert data["direct_positive"]["horizons"][5]["missing_outcome"] == 3
        assert data["coverage"]["toss_ai"]["not_collected"] == 6


@pytest.mark.parametrize(
    ("receipt", "observation", "ingest", "eligible"),
    [
        (CAPTURE.replace(hour=0) - timedelta(seconds=1), BEFORE, BEFORE, False),
        (BEFORE, AFTER, BEFORE, False),
        (BEFORE, None, BEFORE, False),
        (BEFORE, BEFORE, CAPTURE, False),
        (BEFORE, BEFORE, BEFORE, True),
    ],
)
def test_toss_uses_receipt_day_and_independent_provider_and_load_cutoffs(
    receipt, observation, ingest, eligible
):
    signal = Signal(1, CAPTURE.date(), "A", CAPTURE)
    inputs = attach(signal, [toss(receipt, observation, ingest)], {})
    assert direct_positive(inputs) is eligible


def test_overwritten_news_history_is_reported_as_unknown_overlay_membership():
    signal = Signal(1, CAPTURE.date(), "A", CAPTURE)
    values = vars(Evidence("news", BEFORE, "direct", 1)) | {"history_unavailable": True}
    inputs = attach(signal, [SimpleNamespace(**values)], {})
    result = compare([signal], {signal.id: inputs}, {})["groups"]["A"]
    assert result["overlay_membership_unknown"] == 1
    assert result["coverage"]["news"]["history_unavailable_signals"] == 1
    assert (
        result["direct_positive"]["signals"] == result["matched_count"]["signals"] == 0
    )


@pytest.mark.asyncio
async def test_reader_keeps_disclosure_receipts_without_assuming_partition_completeness():
    # No database: exercise the reader's actual SQL dispatch and aggregate output.
    rows = [
        SimpleNamespace(
            id=i,
            session_date=CAPTURE.date(),
            grp="A",
            symbol=str(i),
            capture_time=CAPTURE.replace(hour=19),
        )
        for i in (1, 2)
    ]
    events = [
        SimpleNamespace(
            id=1,
            source="dart",
            received=CAPTURE.replace(hour=18),
            link=None,
            direction=None,
            history_unavailable=True,
            observed=None,
            ingested=None,
        )
    ]
    statements = []

    async def execute(statement, params=None):
        sql = str(statement)
        statements.append(sql)
        if "public.market_event_ingestion_partitions" in sql:
            pytest.fail("generic partition status cannot prove symbol coverage")
        if "public.market_events" in sql:
            assert "e.updated_at >= s.capture_time AS history_unavailable" in sql
            assert "AND e.updated_at < s.capture_time" not in sql
            return SimpleNamespace(all=lambda: events)
        if "FROM research.kr_swing_signals" in sql and "WITH cohort" not in sql:
            return SimpleNamespace(all=lambda: rows)
        return SimpleNamespace(all=list)

    read = getattr(nonprice, "_read_report", None) or nonprice.read_report
    result = await read(
        SimpleNamespace(execute=execute), CAPTURE.date(), CAPTURE.date()
    )
    assert statements[0].endswith("READ ONLY")
    coverage = result["groups"]["A"]["coverage"]["dart"]
    assert coverage["present"] == coverage["history_unavailable_signals"] == 1
    assert coverage["not_collected"] == 1
    assert coverage["confirmed_none"] == 0


def test_cli_refuses_current_draft_before_opening_database(monkeypatch, capsys):
    import sys

    from app.core import db

    db_session = AsyncMock(side_effect=AssertionError("DB session opened"))
    monkeypatch.setattr(db, "AsyncSessionLocal", db_session)
    monkeypatch.setattr(
        sys,
        "argv",
        ["nonprice", "report", "--from", "2026-12-04", "--to", "2026-12-04"],
    )
    with pytest.raises(SystemExit) as exc:
        nonprice.main()
    assert exc.value.code == 2
    assert "forward_window_not_frozen" in capsys.readouterr().err
    db_session.assert_not_called()


def test_seal_requires_closed_window_exact_range_and_registered_manifest(tmp_path):
    folder = tmp_path / "research/experiments"
    folder.mkdir(parents=True)
    manifest = {
        "hypothesis_id": "HK-8230-kr-swing-200d",
        "status": "sealed",
        "splits": {
            "test": {"kind": "prospective_seal", "period": ["2026-12-04", "2027-01-05"]}
        },
    }
    sha = canonical_sha256(manifest)
    (folder / "manifest.json").write_text(json.dumps(manifest))
    report = (
        f"Experiment-Manifest-Sha256: {sha}\n"
        "Experiment-Test-Look: yes\n"
        "KR-Swing-Forward-Look: 2026-12-04..2027-01-05\n"
    )
    (folder / "look.md").write_text(report)
    look = {
        "seq": 1,
        "at": "2027-01-06",
        "manifest_sha256": sha,
        "report": "research/experiments/look.md",
        "report_sha256": hashlib.sha256(report.encode()).hexdigest(),
    }
    hypothesis = {
        "id": manifest["hypothesis_id"],
        "manifest": "research/experiments/manifest.json",
        "manifest_sha256": sha,
        "status": "running",
        "k": 1,
        "test_looks": [look],
    }

    def save_registry():
        (folder / "registry.json").write_text(json.dumps({"hypotheses": [hypothesis]}))

    start = nonprice.date.fromisoformat("2026-12-04")
    end = nonprice.date.fromisoformat("2027-01-05")
    save_registry()
    with pytest.raises(ValueError, match="forward_window_open_or_range_outside"):
        nonprice._require_forward_look(start, end, today=end, root=tmp_path)
    today = end + timedelta(days=1)
    nonprice._require_forward_look(start, end, today=today, root=tmp_path)
    with pytest.raises(ValueError, match="forward_look_not_registered"):
        nonprice._require_forward_look(
            start + timedelta(days=1), end, today=today, root=tmp_path
        )
    look["manifest_sha256"] = "0" * 64
    save_registry()
    with pytest.raises(ValueError, match="forward_look_not_registered"):
        nonprice._require_forward_look(start, end, today=today, root=tmp_path)


def test_toss_query_projects_receipt_instead_of_ingestion():
    projection = str(nonprice._EVENTS).split("UNION ALL")[-1]
    assert "SELECT s.id, 'toss_ai', t.first_received_at" in projection
    assert "t.first_received_at >= s.day_start" in projection
    assert "t.ingested_at < s.capture_time" in projection
    assert "t.observed_at < s.capture_time" in projection
