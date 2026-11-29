from __future__ import annotations

from datetime import date

import pytest

from research.usdm_trend_baseline.data import (
    DataGap,
    SealedWindowRefused,
    load_panel,
)

from .helpers import funding_csv, kline_csv, publish


def _publish_january(root, *, klines=None, mark=None, funding=None):
    publish(root, "um_klines_1h", "BTCUSDT", "2024-01", klines or kline_csv(744))
    publish(
        root,
        "um_markPriceKlines_1h",
        "BTCUSDT",
        "2024-01",
        mark or kline_csv(744, 101.0),
    )
    publish(root, "fundingRate", "BTCUSDT", "2024-01", funding or funding_csv())


def test_complete_window_keeps_trade_mark_and_funding_separate(tmp_path) -> None:
    _publish_january(tmp_path)
    panel = load_panel(
        tmp_path,
        symbols=("BTCUSDT",),
        start=date(2024, 1, 1),
        end=date(2024, 1, 4),
    )
    series = panel.series["BTCUSDT"]
    assert len(panel.hours_ms) == 72
    assert series.trade_open[0] == pytest.approx(100.0)
    assert series.mark_open[0] == pytest.approx(101.0)
    assert series.funding_rate[0] == pytest.approx(0.0001)
    assert series.funding_rate[1] != series.funding_rate[1]  # NaN: no settlement
    assert len(panel.provenance) == 3


def test_missing_hour_stops_the_run(tmp_path) -> None:
    _publish_january(tmp_path, klines=kline_csv(744, skip={5}))
    with pytest.raises(DataGap, match="missing hourly bars"):
        load_panel(
            tmp_path,
            symbols=("BTCUSDT",),
            start=date(2024, 1, 1),
            end=date(2024, 1, 4),
        )


def test_funding_gap_longer_than_eight_hours_stops_the_run(tmp_path) -> None:
    _publish_january(tmp_path, funding=funding_csv(skip_hours={8}))
    with pytest.raises(DataGap, match="funding gap"):
        load_panel(
            tmp_path,
            symbols=("BTCUSDT",),
            start=date(2024, 1, 1),
            end=date(2024, 1, 4),
        )


def test_window_reaching_past_the_sealed_boundary_is_refused(tmp_path) -> None:
    with pytest.raises(SealedWindowRefused):
        load_panel(tmp_path, symbols=("BTCUSDT",), end=date(2025, 1, 2))


def _funding_with_jitter(offset_ms: int) -> str:
    from .helpers import JAN_2024_MS

    lines = ["calc_time,funding_interval_hours,last_funding_rate"]
    for h in range(0, 31 * 24, 8):
        lines.append(f"{JAN_2024_MS + h * 3_600_000 + offset_ms},8,0.00010000")
    return "\n".join(lines) + "\n"


def test_funding_jitter_under_a_second_is_snapped_to_the_hour(tmp_path) -> None:
    _publish_january(tmp_path, funding=_funding_with_jitter(47))
    panel = load_panel(
        tmp_path,
        symbols=("BTCUSDT",),
        start=date(2024, 1, 1),
        end=date(2024, 1, 4),
    )
    assert panel.series["BTCUSDT"].funding_rate[0] == pytest.approx(0.0001)


def test_funding_timestamp_several_seconds_off_the_hour_is_refused(tmp_path) -> None:
    _publish_january(tmp_path, funding=_funding_with_jitter(5_000))
    with pytest.raises(DataGap, match="within 1s"):
        load_panel(
            tmp_path,
            symbols=("BTCUSDT",),
            start=date(2024, 1, 1),
            end=date(2024, 1, 4),
        )
