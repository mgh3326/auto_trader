from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime

import pytest

from research.crypto_universe.public_http import DisallowedUrlError, check_url
from research.perp_xvenue.analysis import analyze
from research.perp_xvenue.fetch import CaptureError, capture


class FakeFetch:
    def __init__(self, payload: object, status: int = 200) -> None:
        self.body = json.dumps(payload, separators=(",", ":")).encode()
        self.status = status
        self.urls: list[str] = []

    def __call__(self, url: str):
        from research.crypto_universe.public_http import FetchResponse

        self.urls.append(url)
        return FetchResponse(self.status, self.body)


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def test_capture_is_public_path_allowlisted_and_write_once(tmp_path) -> None:
    fetch = FakeFetch(
        {"code": "0", "data": [{"fundingTime": "1000", "fundingRate": "0.001"}]}
    )
    first = capture(
        tmp_path,
        "okx",
        "BTC",
        "funding",
        _dt("2026-11-01T00:00:00"),
        _dt("2026-11-02T00:00:00"),
        fetch=fetch,
        pause=0,
    )
    second = capture(
        tmp_path,
        "okx",
        "BTC",
        "funding",
        _dt("2026-11-01T00:00:00"),
        _dt("2026-11-02T00:00:00"),
        fetch=fetch,
        pause=0,
    )

    assert first.sha256 == hashlib.sha256(first.path.read_bytes()).hexdigest()
    assert first.rows == 1
    assert second.sha256 == first.sha256
    assert len(fetch.urls) == 1
    assert len((tmp_path / "manifest.jsonl").read_text().splitlines()) == 1
    check_url(fetch.urls[0])


def test_existing_unmanifested_capture_fails_closed(tmp_path) -> None:
    path = tmp_path / "binance" / "funding" / "BTC" / "20261101T0000-20261102T0000.json"
    path.parent.mkdir(parents=True)
    path.write_text("[]")
    with pytest.raises(CaptureError, match="matching manifest"):
        capture(
            tmp_path,
            "binance",
            "BTC",
            "funding",
            _dt("2026-11-01T00:00:00"),
            _dt("2026-11-02T00:00:00"),
            fetch=FakeFetch([]),
            pause=0,
        )


def test_order_and_account_paths_are_not_allowlisted() -> None:
    with pytest.raises(DisallowedUrlError):
        check_url("https://www.okx.com/api/v5/trade/order")
    with pytest.raises(DisallowedUrlError):
        check_url("https://api.bitget.com/api/v2/mix/order/place-order")


def test_analysis_aligns_funding_and_oi_changes_without_zero_fill(tmp_path) -> None:
    data = {
        "okx": {
            "funding": {
                "code": "0",
                "data": [
                    {"fundingTime": "1000", "fundingRate": "0.0001"},
                    {"fundingTime": "2000", "fundingRate": "0.0002"},
                    {"fundingTime": "3000", "fundingRate": "0.0004"},
                ],
            },
            "open_interest": {
                "code": "0",
                "data": [
                    {"ts": "1000", "oi": "10"},
                    {"ts": "3601000", "oi": "12"},
                    {"ts": "7201000", "oi": "15"},
                ],
            },
        },
        "binance": {
            "funding": [
                {"fundingTime": 1100, "fundingRate": "0.0003"},
                {"fundingTime": 2100, "fundingRate": "0.0002"},
                {"fundingTime": 900000, "fundingRate": "0.0009"},
            ],
            "open_interest": [
                {"timestamp": 1000, "sumOpenInterest": "20"},
                {"timestamp": 3601100, "sumOpenInterest": "23"},
                {"timestamp": 7201100, "sumOpenInterest": "27"},
            ],
        },
    }
    manifest = []
    for provider, series_items in data.items():
        for series, payload in series_items.items():
            path = tmp_path / provider / series / "BTC" / "sample.json"
            path.parent.mkdir(parents=True)
            body = json.dumps(payload).encode()
            path.write_bytes(body)
            manifest.append(
                {
                    "provider": provider,
                    "symbol": "BTC",
                    "series": series,
                    "path": path.relative_to(tmp_path).as_posix(),
                    "sha256": hashlib.sha256(body).hexdigest(),
                }
            )
    (tmp_path / "manifest.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in manifest)
    )

    report = analyze(tmp_path, funding_tolerance_ms=500)
    funding = report["funding_alignment"]["BTC/binance~okx"]
    oi = report["open_interest_change_correlation"]["BTC/binance~okx"]
    assert funding["matched"] == 2
    assert funding["mean_abs_rate_delta"] == pytest.approx(0.0001)
    assert oi["matched_levels"] == 3
    assert oi["delta_change_correlation"] == pytest.approx(1.0)
    assert "unmatched observations are omitted" in oi["note"]
    assert (
        report["binance_spike_classification"]["BTC"]["classification"]
        == "no_binance_spike_above_threshold"
    )


def test_analysis_classifies_a_binance_spike_only_with_both_venues_aligned(
    tmp_path,
) -> None:
    data = {
        "binance": {"funding": [{"fundingTime": 1_000_000, "fundingRate": "0.002"}]},
        "okx": {
            "funding": {
                "code": "0",
                "data": [{"fundingTime": "1000001", "fundingRate": "0.0015"}],
            }
        },
        "bitget": {
            "funding": {
                "code": "00000",
                "data": {
                    "resultList": [
                        {"fundingRateTimestamp": "1000002", "fundingRate": "0.0018"}
                    ]
                },
            }
        },
    }
    manifest = []
    for provider, series_items in data.items():
        for series, payload in series_items.items():
            path = tmp_path / provider / series / "BTC" / "sample.json"
            path.parent.mkdir(parents=True)
            body = json.dumps(payload).encode()
            path.write_bytes(body)
            manifest.append(
                {
                    "provider": provider,
                    "symbol": "BTC",
                    "series": series,
                    "path": path.relative_to(tmp_path).as_posix(),
                    "sha256": hashlib.sha256(body).hexdigest(),
                }
            )
    (tmp_path / "manifest.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in manifest)
    )

    result = analyze(tmp_path)["binance_spike_classification"]["BTC"]
    assert result["classification"] == "shared_across_venues"
    assert result["venues"]["okx"]["same_sign"] is True


def test_analysis_reads_verified_binance_usdm_funding_archive(tmp_path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "BTCUSDT-fundingRate-2026-10.csv",
            "calc_time,funding_interval_hours,last_funding_rate\n1790899200000,8,0.0003\n",
        )
    body = buffer.getvalue()
    path = tmp_path / "binance" / "fundingRate" / "BTCUSDT" / "2026-10.zip"
    path.parent.mkdir(parents=True)
    path.write_bytes(body)
    manifest = tmp_path / "binance" / "manifest.jsonl"
    manifest.write_text(
        json.dumps(
            {
                "kind": "fundingRate",
                "symbol": "BTCUSDT",
                "path": path.relative_to(tmp_path).as_posix(),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        )
        + "\n"
    )
    report_manifest = tmp_path / "manifest.jsonl"
    report_manifest.write_text("")

    result = analyze(tmp_path, start_ms=1790800000000, end_ms=1791000000000)
    assert result["coverage"]["binance/BTC/funding"]["records"] == 1
    path.write_bytes(body + b" ")
    with pytest.raises(ValueError, match="checksum mismatch"):
        analyze(tmp_path, start_ms=1790800000000, end_ms=1791000000000)


def test_analysis_refuses_manifest_paths_outside_capture_root(tmp_path) -> None:
    (tmp_path / "manifest.jsonl").write_text(
        json.dumps(
            {
                "provider": "okx",
                "symbol": "BTC",
                "series": "funding",
                "path": "../outside.json",
                "sha256": "",
            }
        )
        + "\n"
    )
    with pytest.raises(ValueError, match="escapes capture root"):
        analyze(tmp_path)
