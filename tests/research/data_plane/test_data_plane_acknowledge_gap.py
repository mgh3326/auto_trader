"""``acknowledge-gap``: a known outage waives one due gap in ``health``, and
only that. Refused days write nothing; an acknowledgement never fills a day."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from research.data_plane import cli
from research.data_plane.acknowledgements import (
    OUTCOME_ACKNOWLEDGED,
    OUTCOME_ALREADY,
    AcknowledgementRefused,
    acknowledge_gap,
    acknowledgements_path,
    read_acknowledgements,
)
from research.data_plane.calendars import bar_available_at
from research.data_plane.contract import DATASET_BARS, iso, make_row
from research.data_plane.health import DEFAULT_GRACE, check_health
from research.data_plane.store import (
    dataset_lock,
    has_partition,
    manifest_records,
    partition_path,
    publish_partition,
    recorded_dates,
)

# KR sessions Mon 2026-10-26 .. Fri 2026-10-30, then Mon 11-02, Tue 11-03.
WEEK = [date(2026, 10, d) for d in (26, 27, 28, 29, 30)]
FRI_NIGHT = datetime(2026, 10, 30, 13, 0, tzinfo=UTC)  # 22:00 KST Friday
TUE_NIGHT = datetime(2026, 11, 3, 13, 0, tzinfo=UTC)  # 22:00 KST Tuesday


def _seed(root, days):
    for day in days:
        available = bar_available_at("kr", day)
        row = make_row(
            instrument="005930",
            venue="KOSPI",
            event_time=iso(available),
            available_at=iso(available),
            observed_at=iso(available),
            source="fixture",
            source_version="v1",
            bar_date=day.isoformat(),
            open="1",
            high="1",
            low="1",
            close="1",
            volume=1,
        )
        with dataset_lock(root, DATASET_BARS, "kr"):
            publish_partition(
                root,
                dataset=DATASET_BARS,
                market="kr",
                day=day,
                rows=[row],
                meta={"coverage": 1.0},
            )


def _ack(
    root,
    day,
    *,
    now=FRI_NIGHT,
    code="host_outage",
    reason="host offline",
    actor="ops-test",
):
    return acknowledge_gap(
        root,
        market="kr",
        dataset=DATASET_BARS,
        day=day,
        reason_code=code,
        reason=reason,
        actor=actor,
        now=now,
        grace=DEFAULT_GRACE,
    )


def _kinds(report):
    return sorted({(p["kind"], p.get("partition")) for p in report.problems})


@pytest.mark.unit
def test_acknowledged_gap_is_waived_and_listed(tmp_path):
    _seed(tmp_path, [d for d in WEEK if d != date(2026, 10, 28)])
    assert _ack(tmp_path, date(2026, 10, 28)) == OUTCOME_ACKNOWLEDGED

    report = check_health(tmp_path, market="kr", dataset=DATASET_BARS, now=FRI_NIGHT)

    assert report.healthy, report.problems
    assert report.problems == []
    assert report.acknowledged_gaps == [
        {
            "kind": "acknowledged_gap",
            "partition": "2026-10-28",
            "reason": "host_outage",
            "reason_text": "host offline",
            "actor": "ops-test",
            "acknowledged_at": "2026-10-30T13:00:00+00:00",
        }
    ]
    out = report.as_dict()
    assert out["healthy"] is True
    assert out["acknowledged_gaps"] == report.acknowledged_gaps


@pytest.mark.unit
def test_unacknowledged_second_gap_still_fails(tmp_path):
    _seed(
        tmp_path, [d for d in WEEK if d not in (date(2026, 10, 27), date(2026, 10, 28))]
    )
    _ack(tmp_path, date(2026, 10, 27))

    report = check_health(tmp_path, market="kr", dataset=DATASET_BARS, now=FRI_NIGHT)

    assert not report.healthy
    assert _kinds(report) == [("gap", "2026-10-28")]
    assert [g["partition"] for g in report.acknowledged_gaps] == ["2026-10-27"]


@pytest.mark.unit
def test_acknowledgement_never_waives_a_stale_day(tmp_path):
    # 11-02 and 11-03 are due and nothing newer exists: stale, not gap.
    _seed(tmp_path, WEEK)
    assert _ack(tmp_path, date(2026, 11, 2), now=TUE_NIGHT) == OUTCOME_ACKNOWLEDGED

    report = check_health(tmp_path, market="kr", dataset=DATASET_BARS, now=TUE_NIGHT)

    assert not report.healthy
    assert _kinds(report) == [("stale", "2026-11-02"), ("stale", "2026-11-03")]
    assert report.acknowledged_gaps == []


@pytest.mark.unit
def test_torn_acknowledgement_line_does_not_waive_a_gap(tmp_path):
    _seed(tmp_path, [d for d in WEEK if d != date(2026, 10, 28)])
    path = acknowledgements_path(tmp_path, DATASET_BARS, "kr")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"partition_date": "2026-10-28", "reason_code": "host_outage"')

    report = check_health(tmp_path, market="kr", dataset=DATASET_BARS, now=FRI_NIGHT)

    assert _kinds(report) == [("gap", "2026-10-28")]


@pytest.mark.unit
def test_refuses_a_day_that_has_a_partition(tmp_path):
    _seed(tmp_path, WEEK)
    with pytest.raises(AcknowledgementRefused, match="already has a partition"):
        _ack(tmp_path, date(2026, 10, 28))
    assert not acknowledgements_path(tmp_path, DATASET_BARS, "kr").exists()


@pytest.mark.unit
def test_refuses_a_corrupt_partition_even_though_it_is_recorded(tmp_path):
    _seed(tmp_path, WEEK)
    partition_path(tmp_path, DATASET_BARS, "kr", date(2026, 10, 27)).write_bytes(
        b"tampered"
    )

    with pytest.raises(AcknowledgementRefused, match="already has a partition"):
        _ack(tmp_path, date(2026, 10, 27))
    assert not acknowledgements_path(tmp_path, DATASET_BARS, "kr").exists()


@pytest.mark.unit
def test_refuses_a_future_date(tmp_path):
    # 11-02 is after local today (Fri 10-30 KST).
    with pytest.raises(AcknowledgementRefused, match="in the future"):
        _ack(tmp_path, date(2026, 11, 2), now=FRI_NIGHT)
    assert not acknowledgements_path(tmp_path, DATASET_BARS, "kr").exists()


@pytest.mark.unit
def test_refuses_a_day_whose_collection_deadline_has_not_passed(tmp_path):
    # 15:00 KST Friday: today's bar is not due yet.
    undue = datetime(2026, 10, 30, 6, 0, tzinfo=UTC)
    with pytest.raises(AcknowledgementRefused, match="deadline has not passed"):
        _ack(tmp_path, date(2026, 10, 30), now=undue)
    assert not acknowledgements_path(tmp_path, DATASET_BARS, "kr").exists()


@pytest.mark.unit
def test_refuses_a_non_session_day(tmp_path):
    # Sat 2026-10-31 is not a KRX session: it has no deadline, so no gap.
    with pytest.raises(AcknowledgementRefused, match="not a session"):
        _ack(tmp_path, date(2026, 10, 31), now=TUE_NIGHT)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"code": "bad_code"}, "reason code"),
        ({"reason": "   "}, "reason must not be empty"),
        ({"reason": "x" * 201}, "at most 200"),
        ({"reason": "line one\nline two"}, "single line"),
        ({"actor": "  "}, "actor must not be empty"),
        ({"actor": "a" * 65}, "at most 64"),
    ],
)
def test_refuses_bad_reason_or_actor(tmp_path, kwargs, message):
    _seed(tmp_path, [d for d in WEEK if d != date(2026, 10, 28)])
    with pytest.raises(AcknowledgementRefused, match=message):
        _ack(tmp_path, date(2026, 10, 28), **kwargs)
    assert not acknowledgements_path(tmp_path, DATASET_BARS, "kr").exists()


@pytest.mark.unit
def test_naive_now_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="UTC offset"):
        _ack(tmp_path, date(2026, 10, 28), now=datetime(2026, 10, 30, 22, 0))


@pytest.mark.unit
def test_reacknowledging_is_a_noop_and_the_first_record_wins(tmp_path):
    _seed(tmp_path, [d for d in WEEK if d != date(2026, 10, 28)])
    _ack(tmp_path, date(2026, 10, 28), reason="first", code="host_outage")

    second = _ack(tmp_path, date(2026, 10, 28), reason="second", code="other")

    assert second == OUTCOME_ALREADY
    lines = acknowledgements_path(tmp_path, DATASET_BARS, "kr").read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["reason"] == "first"
    assert json.loads(lines[0])["reason_code"] == "host_outage"


@pytest.mark.unit
def test_records_are_append_only_jsonl_with_utc_time(tmp_path):
    _seed(
        tmp_path, [d for d in WEEK if d not in (date(2026, 10, 27), date(2026, 10, 28))]
    )
    kst = timezone(timedelta(hours=9))
    _ack(tmp_path, date(2026, 10, 27), now=FRI_NIGHT.astimezone(kst))
    _ack(tmp_path, date(2026, 10, 28), now=FRI_NIGHT.astimezone(kst), code="other")

    lines = acknowledgements_path(tmp_path, DATASET_BARS, "kr").read_text().splitlines()
    records = [json.loads(line) for line in lines]
    assert [r["partition_date"] for r in records] == ["2026-10-27", "2026-10-28"]
    assert set(records[0]) == {
        "schema",
        "market",
        "dataset",
        "partition_date",
        "reason_code",
        "reason",
        "actor",
        "acknowledged_at",
    }
    assert records[0]["market"] == "kr"
    assert records[0]["dataset"] == DATASET_BARS
    assert records[0]["acknowledged_at"] == "2026-10-30T13:00:00+00:00"
    assert records[1]["reason_code"] == "other"
    assert sorted(read_acknowledgements(tmp_path, DATASET_BARS, "kr")) == [
        date(2026, 10, 27),
        date(2026, 10, 28),
    ]


@pytest.mark.unit
def test_acknowledgement_writes_no_partition_and_readers_skip_it(tmp_path):
    days = [d for d in WEEK if d != date(2026, 10, 28)]
    _seed(tmp_path, days)
    _ack(tmp_path, date(2026, 10, 28))

    # Every reader of partitions works from the manifest, which never gains a
    # record for an acknowledged day: nothing is enumerated or filled for it.
    assert recorded_dates(tmp_path, DATASET_BARS, "kr") == days
    assert date(2026, 10, 28).isoformat() not in manifest_records(
        tmp_path, DATASET_BARS, "kr"
    )
    assert not has_partition(tmp_path, DATASET_BARS, "kr", date(2026, 10, 28))
    assert not partition_path(tmp_path, DATASET_BARS, "kr", date(2026, 10, 28)).exists()


@pytest.mark.unit
def test_cli_acknowledge_then_health_exit_codes(tmp_path, capsys):
    _seed(tmp_path, [d for d in WEEK if d != date(2026, 10, 28)])
    base = [
        "acknowledge-gap",
        "--root",
        str(tmp_path),
        "--market",
        "kr",
        "--dataset",
        "bars_1d",
        "--reason-code",
        "host_outage",
        "--reason",
        "host offline",
        "--actor",
        "ops-test",
        "--now",
        FRI_NIGHT.isoformat(),
    ]

    code = cli.main([*base, "--date", "2026-10-28"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == OUTCOME_ACKNOWLEDGED

    code = cli.main([*base, "--date", "2026-10-28"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == OUTCOME_ALREADY

    code = cli.main([*base, "--date", "2026-11-02"])  # future: refused, nothing written
    captured = capsys.readouterr()
    assert code == 2
    assert "acknowledge refused" in captured.err
    assert (
        len(
            acknowledgements_path(tmp_path, DATASET_BARS, "kr").read_text().splitlines()
        )
        == 1
    )

    code = cli.main(
        [
            "health",
            "--root",
            str(tmp_path),
            "--market",
            "kr",
            "--dataset",
            "bars_1d",
            "--now",
            FRI_NIGHT.isoformat(),
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["healthy"] is True
    assert [g["partition"] for g in out["acknowledged_gaps"]] == ["2026-10-28"]


@pytest.mark.unit
def test_cli_rejects_a_malformed_date(tmp_path):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(
            [
                "acknowledge-gap",
                "--root",
                str(tmp_path),
                "--market",
                "kr",
                "--dataset",
                "bars_1d",
                "--date",
                "2026/10/28",
                "--reason-code",
                "other",
                "--reason",
                "x",
                "--actor",
                "ops",
            ]
        )
