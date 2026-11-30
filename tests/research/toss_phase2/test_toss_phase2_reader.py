from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from research.toss_phase2 import contract as contract_module
from research.toss_phase2.contract import (
    SOURCE,
    STAGING_CONTRACT,
    VALUE_SEMANTICS,
    StagingContractError,
)
from research.toss_phase2.read import (
    BAR_START_COLUMN,
    iter_fragments,
    read_symbol,
    read_symbol_day,
    staging_manifest,
    symbol_universe,
)

KST = timezone(timedelta(hours=9))
BATCH_ID = "toss-phase2-staging-20260804T103028"
SYMBOL = "005930"


def _kst(day: str, clock: str) -> datetime:
    hour, minute = (int(part) for part in clock.split(":"))
    year, month, day_of_month = (int(part) for part in day.split("-"))
    return datetime(year, month, day_of_month, hour, minute, tzinfo=KST)


def _row(
    *,
    end_kst: datetime,
    close: float = 11_000.0,
    volume: float = 10.0,
    padding: bool = False,
    segment: str = "KRX_REGULAR",
    symbol: str = SYMBOL,
) -> dict[str, object]:
    return {
        "time_utc": end_kst.astimezone(UTC),
        "session_date_kst": end_kst.date(),
        "symbol": symbol,
        "session_segment": segment,
        "source": SOURCE,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": volume,
        "value": close * volume,
        "value_semantics": VALUE_SEMANTICS,
        "is_padding": padding,
        "pre_nxt": None,
        "retrieved_at": datetime(2026, 8, 4, tzinfo=UTC),
        "batch_id": BATCH_ID,
    }


def _write_manifest(root: Path, *, artifact_state: str = STAGING_CONTRACT) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        json.dumps({"artifact_state": artifact_state, "batch_id": BATCH_ID}),
        encoding="utf-8",
    )


def _write_page(
    root: Path,
    rows: list[dict[str, object]],
    *,
    request_before: str,
    next_before: str | None,
    symbol: str = SYMBOL,
    artifact_state: str = STAGING_CONTRACT,
    time_unit: str = "us",
) -> Path:
    table = pa.Table.from_pylist(rows)
    if time_unit != "us":
        index = table.schema.get_field_index("time_utc")
        table = table.set_column(
            index,
            "time_utc",
            table.column("time_utc").cast(pa.timestamp(time_unit, tz="UTC")),
        )
    metadata = {
        b"artifact_state": artifact_state.encode(),
        b"source": SOURCE.encode(),
        b"value_semantics": VALUE_SEMANTICS.encode(),
        b"batch_id": BATCH_ID.encode(),
        b"symbol": symbol.encode(),
        b"request_before": request_before.encode(),
    }
    if next_before is not None:
        metadata[b"next_before"] = next_before.encode()
    table = table.replace_schema_metadata(metadata)
    directory = root / "data" / f"symbol={symbol}"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"part-{len(list(directory.glob('*.parquet'))):04d}.parquet"
    pq.write_table(table, path)
    return path


def test_read_symbol_day_returns_bar_start_order_and_end_labels(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    rows = [
        _row(end_kst=_kst("2026-08-03", "09:03")),
        _row(end_kst=_kst("2026-08-03", "09:01")),
        _row(end_kst=_kst("2026-08-03", "09:02")),
    ]
    _write_page(
        tmp_path,
        rows,
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )

    table = read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3))

    assert table.num_rows == 3
    starts = table.column(BAR_START_COLUMN).to_pylist()
    ends = table.column("time_utc").to_pylist()
    assert [value.astimezone(KST).strftime("%H:%M") for value in starts] == [
        "09:00",
        "09:01",
        "09:02",
    ]
    assert [value.astimezone(KST).strftime("%H:%M") for value in ends] == [
        "09:01",
        "09:02",
        "09:03",
    ]


def test_padding_modes(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    _write_page(
        tmp_path,
        [
            _row(end_kst=_kst("2026-08-03", "09:01")),
            _row(end_kst=_kst("2026-08-03", "09:02"), volume=0.0, padding=True),
        ],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )

    dropped = read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3), padding="drop")
    kept = read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3), padding="keep")
    only = read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3), padding="only")

    assert dropped.num_rows == 1
    assert kept.num_rows == 2
    assert only.num_rows == 1
    assert only.column("is_padding").to_pylist() == [True]
    with pytest.raises(ValueError, match="padding must be one of"):
        read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3), padding="all")


def test_day_filter_excludes_other_day_pages_without_validating_them(
    tmp_path: Path,
) -> None:
    _write_manifest(tmp_path)
    _write_page(
        tmp_path,
        [_row(end_kst=_kst("2026-08-03", "09:01"))],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )
    broken = _row(end_kst=_kst("2026-08-04", "09:01"))
    broken["value"] = 1.0  # not close * volume
    _write_page(
        tmp_path,
        [broken],
        request_before="2026-08-04T15:30:00+09:00",
        next_before="2026-08-04T09:00:00+09:00",
    )

    table = read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3))

    assert table.num_rows == 1
    assert table.column("session_date_kst").to_pylist() == [date(2026, 8, 3)]


def test_synthetic_value_mismatch_is_rejected(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    bad = _row(end_kst=_kst("2026-08-03", "09:01"))
    bad["value"] = 12_345.0
    _write_page(
        tmp_path,
        [bad],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )

    with pytest.raises(StagingContractError, match="synthetic_value_mismatch"):
        read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3))


def test_padding_semantics_mismatch_is_rejected(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    bad = _row(end_kst=_kst("2026-08-03", "09:01"), volume=0.0, padding=False)
    _write_page(
        tmp_path,
        [bad],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )

    with pytest.raises(StagingContractError, match="invalid_padding_semantics"):
        read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3))


def test_staging_contract_mismatch_is_rejected(tmp_path: Path) -> None:
    _write_manifest(tmp_path, artifact_state="BACKTEST_INPUT")

    with pytest.raises(
        StagingContractError, match="unexpected_staging_manifest_contract"
    ):
        staging_manifest(tmp_path)


def test_duplicate_bar_end_key_is_rejected(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    row = _row(end_kst=_kst("2026-08-03", "09:01"))
    _write_page(
        tmp_path,
        [row],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )
    _write_page(
        tmp_path,
        [row],
        request_before="2026-08-03T15:31:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )

    with pytest.raises(StagingContractError, match="duplicate_time_key"):
        read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3))


def test_empty_initial_page_cursor_is_unbounded(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    _write_page(
        tmp_path,
        [_row(end_kst=_kst("2026-08-03", "09:01"))],
        request_before="",
        next_before=None,
    )

    table = read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3))

    assert table.num_rows == 1


def test_symbol_universe_lists_only_symbol_partitions(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    _write_page(
        tmp_path,
        [_row(end_kst=_kst("2026-08-03", "09:01"))],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )
    _write_page(
        tmp_path,
        [_row(end_kst=_kst("2026-08-03", "09:01"), symbol="000660")],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
        symbol="000660",
    )

    assert symbol_universe(tmp_path) == ["000660", "005930"]


def test_contract_constants_are_shared_with_collector_and_loader() -> None:
    from research.toss_phase2 import collect, load

    for module in (collect, load):
        assert module.STAGING_CONTRACT == contract_module.STAGING_CONTRACT
        assert module.SOURCE == contract_module.SOURCE
        assert module.VALUE_SEMANTICS == contract_module.VALUE_SEMANTICS
    assert load.REQUIRED_COLUMNS == contract_module.REQUIRED_COLUMNS
    assert load.NULLABLE_COLUMNS == contract_module.NULLABLE_COLUMNS
    assert load.VALID_SESSION_SEGMENTS == contract_module.VALID_SESSION_SEGMENTS


def test_loader_wraps_contract_errors_as_validation_errors(tmp_path: Path) -> None:
    from research.toss_phase2 import load

    _write_manifest(tmp_path)
    bad = _row(end_kst=_kst("2026-08-03", "09:01"))
    bad["value"] = 1.0
    table = pa.Table.from_pylist([bad])
    with pytest.raises(load.StagingValidationError, match="synthetic_value_mismatch"):
        load._validate_batch(
            table.to_batches()[0],
            symbol=SYMBOL,
            batch_id=BATCH_ID,
            path=tmp_path / "part-test.parquet",
        )


def test_end_utc_alone_filters_rows(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    _write_page(
        tmp_path,
        [
            _row(end_kst=_kst("2026-08-03", "09:01")),
            _row(end_kst=_kst("2026-08-03", "10:01")),
            _row(end_kst=_kst("2026-08-03", "11:01")),
        ],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )

    table = read_symbol(tmp_path, SYMBOL, end_utc=_kst("2026-08-03", "10:30"))

    ends = [
        value.astimezone(KST).strftime("%H:%M")
        for value in table.column("time_utc").to_pylist()
    ]
    assert ends == ["09:01", "10:01"]


def test_naive_window_bounds_are_rejected(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    _write_page(
        tmp_path,
        [_row(end_kst=_kst("2026-08-03", "09:01"))],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )
    naive = datetime(2026, 8, 3, 9, 0)

    with pytest.raises(ValueError, match="start_utc must be timezone-aware"):
        read_symbol(tmp_path, SYMBOL, start_utc=naive)
    with pytest.raises(ValueError, match="end_utc must be timezone-aware"):
        read_symbol(tmp_path, SYMBOL, end_utc=naive)
    with pytest.raises(ValueError, match="start_utc must be timezone-aware"):
        list(iter_fragments(tmp_path, SYMBOL, start_utc=naive))


def test_millisecond_time_unit_page_is_rejected_before_conversion(
    tmp_path: Path,
) -> None:
    _write_manifest(tmp_path)
    _write_page(
        tmp_path,
        [_row(end_kst=_kst("2026-08-03", "09:01"))],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
        time_unit="ms",
    )

    with pytest.raises(
        StagingContractError, match="unexpected_column_type:time_utc:timestamp"
    ):
        read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3))


def _write_nanosecond_page(root: Path, *, ticks: int) -> None:
    """Write a page whose time_utc carries one exact nanosecond tick."""

    row = _row(end_kst=_kst("2026-08-03", "09:01"))
    table = pa.Table.from_pylist([row])
    index = table.schema.get_field_index("time_utc")
    nanos = pa.array([ticks], type=pa.int64()).cast(pa.timestamp("ns", tz="UTC"))
    table = table.set_column(index, "time_utc", nanos)
    metadata = {
        b"artifact_state": STAGING_CONTRACT.encode(),
        b"source": SOURCE.encode(),
        b"value_semantics": VALUE_SEMANTICS.encode(),
        b"batch_id": BATCH_ID.encode(),
        b"symbol": SYMBOL.encode(),
        b"request_before": b"2026-08-03T15:30:00+09:00",
        b"next_before": b"2026-08-03T09:00:00+09:00",
    }
    directory = root / "data" / f"symbol={SYMBOL}"
    directory.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        table.replace_schema_metadata(metadata),
        directory / "part-0000.parquet",
    )


def test_nanosecond_page_with_sub_microsecond_tick_is_rejected(
    tmp_path: Path,
) -> None:
    _write_manifest(tmp_path)
    # 2026-08-03T00:01:00.000000001Z: a minute boundary plus one nanosecond.
    # to_pylist() would silently drop the tick, so only a physical-type check
    # before conversion can refuse it.
    base_us = int(datetime(2026, 8, 3, 0, 1, tzinfo=UTC).timestamp()) * 1_000_000
    _write_nanosecond_page(tmp_path, ticks=base_us * 1_000 + 1)

    with pytest.raises(
        StagingContractError, match="unexpected_column_type:time_utc:timestamp"
    ):
        read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3))


def test_pre_nxt_arrow_null_reads_back_as_bool(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    _write_page(
        tmp_path,
        [_row(end_kst=_kst("2026-08-03", "09:01"))],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )

    table = read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3))

    assert table.schema.field("pre_nxt").type == pa.bool_()
    assert table.column("pre_nxt").null_count == table.num_rows


def test_bool_pre_nxt_page_is_accepted_and_non_bool_is_rejected(
    tmp_path: Path,
) -> None:
    _write_manifest(tmp_path)
    launched = _row(end_kst=_kst("2026-08-03", "09:01"))
    launched["pre_nxt"] = True
    _write_page(
        tmp_path,
        [launched],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )

    table = read_symbol_day(tmp_path, SYMBOL, date(2026, 8, 3))
    assert table.column("pre_nxt").to_pylist() == [True]

    bad_root = tmp_path / "bad"
    _write_manifest(bad_root)
    stringly = _row(end_kst=_kst("2026-08-03", "09:01"))
    stringly["pre_nxt"] = "yes"
    _write_page(
        bad_root,
        [stringly],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )
    with pytest.raises(
        StagingContractError, match="unexpected_column_type:pre_nxt:string"
    ):
        read_symbol_day(bad_root, SYMBOL, date(2026, 8, 3))


def test_empty_and_non_empty_results_share_one_schema(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    _write_page(
        tmp_path,
        [_row(end_kst=_kst("2026-08-03", "09:01"))],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )

    empty = read_symbol(
        tmp_path,
        SYMBOL,
        end_utc=_kst("2026-08-03", "08:00"),
    )
    non_empty = read_symbol(tmp_path, SYMBOL, session_date=date(2026, 8, 3))

    assert empty.num_rows == 0
    assert [(f.name, f.type) for f in empty.schema] == [
        (f.name, f.type) for f in non_empty.schema
    ]
    combined = pa.concat_tables([empty, non_empty])
    assert combined.num_rows == non_empty.num_rows


def test_empty_window_keeps_schema_projection_and_bar_start(tmp_path: Path) -> None:
    _write_manifest(tmp_path)
    _write_page(
        tmp_path,
        [_row(end_kst=_kst("2026-08-03", "09:01"))],
        request_before="2026-08-03T15:30:00+09:00",
        next_before="2026-08-03T09:00:00+09:00",
    )

    table = read_symbol(
        tmp_path,
        SYMBOL,
        end_utc=_kst("2026-08-03", "08:00"),
        columns=("close",),
    )

    assert table.num_rows == 0
    assert table.column_names == ["close", BAR_START_COLUMN]
    assert table.schema.field("close").type == pa.float64()
    assert table.schema.field(BAR_START_COLUMN).type == pa.timestamp("us", tz="UTC")
